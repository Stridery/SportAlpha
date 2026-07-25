"""Runner: wires venue clients -> shared PairState -> live console. No strategy,
no disk — just streams both venues' bid/ask (outcome Y and inverse N) in real
time for live testing.

Single event loop, single process => one clock stamps every event, so the
recv_ts on Kalshi and Polymarket US ticks are directly comparable.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from .config import AppConfig, KalshiCreds, PolyUSCreds
from .events import BookTop, PairState
from .kalshi_auth import resolve_private_key
from .kalshi_ws import KalshiClient, _Book
from .poly_us_ws import PolyUSClient, _px as _poly_px, _qty as _poly_qty
from .strategy import HedgeArb

log = logging.getLogger("runner")
olog = logging.getLogger("opp")   # opportunity records (with the full snapshot)

# Public read-only orderbook REST base per Kalshi env (market data needs no auth).
KALSHI_REST = {
    "prod": "https://api.elections.kalshi.com/trade-api/v2",
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
}


def _fmt_book(bt) -> str:
    """Full ladder dump for one venue, best price first."""
    if bt is None:
        return "None"
    bids = sorted(bt.bids, key=lambda x: -x[0])
    asks = sorted(bt.asks, key=lambda x: x[0])
    def f(levels):
        return "[" + ", ".join(f"{pr:.3f}x{s:.0f}" for pr, s in levels) + "]"
    return f"bids={f(bids)} asks={f(asks)}"


# --- helpers shared by the two-leg dry-run simulation (all in outcome=YES space) ---
def _apply_invert(bids, asks, invert):
    """Same normalization as _ingest: if inverted, complement every price and swap
    sides so the book represents `outcome` (YES)."""
    if invert:
        return ([(1.0 - p, s) for p, s in asks], [(1.0 - p, s) for p, s in bids])
    return bids, asks


def _buy_ladder(bids, asks, side):
    """Buy ladder (price ASC) for a leg. side ending 'YES' -> lift the asks;
    ending 'NO' -> buy the complement of the YES bids. Matches strategy.evaluate."""
    if side.endswith("YES"):
        return sorted(asks)
    return sorted((1.0 - p, s) for p, s in bids)


def _avail_at(ladder, limit):
    """Shares on `ladder` buyable at price <= limit (the leg's fill limit)."""
    if limit is None:
        return 0.0
    return sum(s for p, s in ladder if p <= limit + 1e-9)


def _top(bids, asks):
    bid = max((p for p, _ in bids), default=None)
    ask = min((p for p, _ in asks), default=None)
    return bid, ask


def _f(v):
    return f"{v:.3f}" if v is not None else "  -  "


def _mismatch(ab, aa, fb, fa, tol=0.01):
    """Flag if API top-of-book and the WS feed disagree beyond `tol`."""
    for x, y in ((ab, fb), (aa, fa)):
        if x is not None and y is not None and abs(x - y) > tol:
            return "  <-- API/feed MISMATCH"
    return ""


class Runner:
    def __init__(self, config: AppConfig, kalshi_creds: KalshiCreds,
                 poly_creds: PolyUSCreds,
                 kalshi_enabled: bool = True, poly_enabled: bool = True,
                 print_updates: bool = True):
        self.config = config
        self.kalshi_creds = kalshi_creds
        self.poly_creds = poly_creds
        self.print_updates = print_updates
        self._n = 0  # tick counter for the live print
        self.kalshi_enabled = kalshi_enabled and kalshi_creds.enabled
        self.poly_enabled = poly_enabled and poly_creds.enabled

        self.states = {p.name: PairState(p.name) for p in config.pairs}
        self.k_to_pair = {p.kalshi_market_ticker: p.name for p in config.pairs}
        self.p_to_pair = {p.poly_market_slug: p.name for p in config.pairs}
        self.pair_kalshi_ticker = {p.name: p.kalshi_market_ticker for p in config.pairs}
        self.pair_poly_slug = {p.name: p.poly_market_slug for p in config.pairs}
        # per (pair, venue) invert flag: if set, use 1-price so the leg represents `outcome`
        self.invert = {}
        for p in config.pairs:
            self.invert[(p.name, "kalshi")] = p.kalshi_invert
            self.invert[(p.name, "poly")] = p.poly_invert
        self.strategies = [HedgeArb(max_cost=config.max_cost,
                                    kalshi_depth_multiple=config.kalshi_depth_multiple,
                                    min_shares=config.min_shares)]
        # per-pair latch: a (pair, kind) here has an opportunity we've already acted
        # on and whose edge is still standing; it re-arms when the edge disappears.
        self._fired: set = set()
        self._sampled: set = set()   # pairs that have logged their first both-sided sample
        # two-leg dry-run simulation: background tasks + a per-pair in-flight guard
        # so a standing edge can't spawn overlapping sims; lazy async Poly client.
        self._sim_tasks: set = set()
        self._sim_inflight: set = set()
        self._poly_api = None
        self._log_mapping(config)
        log.info("strategy: hedge (fire when both legs cost < %.2f and trade >= %.0f sh; "
                 "Poly leg first, then Kalshi second leg with >=%.1fx depth)",
                 config.max_cost, config.min_shares, config.kalshi_depth_multiple)

    # --- venue callbacks (hot path); bids/asks are full ladders (price, size) ---
    def _on_kalshi_top(self, ticker, bids, asks, recv_ts, mono_ns):
        self._ingest("kalshi", ticker, self.k_to_pair.get(ticker),
                     bids, asks, recv_ts, mono_ns)

    def _on_poly_top(self, slug, bids, asks, recv_ts, mono_ns, src_ts=None):
        self._ingest("poly", slug, self.p_to_pair.get(slug),
                     bids, asks, recv_ts, mono_ns, src_ts)

    def _log_mapping(self, config):
        log.info("outcome mapping (both legs must equal `outcome`):")
        for p in config.pairs:
            log.info("  [%s] outcome=%r", p.name, p.outcome)
            log.info("      kalshi %s invert=%s -> %s",
                     p.kalshi_market_ticker, p.kalshi_invert,
                     "1-price" if p.kalshi_invert else "price")
            log.info("      poly   %s invert=%s -> %s",
                     p.poly_market_slug, p.poly_invert,
                     "1-price" if p.poly_invert else "price")

    def _ingest(self, venue, instrument, pair, bids, asks, recv_ts, mono_ns, src_ts=None):
        if pair is None:
            return
        if self.invert.get((pair, venue)):
            # represent the OTHER outcome: complement every level (1 - price) and
            # swap sides (old asks -> new bids, old bids -> new asks). Unsorted.
            bids, asks = (
                [(1.0 - p, s) for p, s in asks],
                [(1.0 - p, s) for p, s in bids],
            )
        bt = BookTop(venue=venue, pair=pair, instrument=instrument,
                     bids=bids, asks=asks, recv_ts=recv_ts, mono_ns=mono_ns, src_ts=src_ts)
        setattr(self.states[pair], venue, bt)
        self._n += 1
        if self.print_updates:
            self._print_update(venue, pair, recv_ts)
        st = self.states[pair]
        # one-shot sample per pair once BOTH venues have reported, so the startup
        # section shows real prices to eyeball the mapping (aligned = correct) and
        # liveness — logged even under --quiet.
        if pair not in self._sampled and st.kalshi is not None and st.poly is not None:
            self._sampled.add(pair)
            log.info("sample [%s] K %s | P %s", pair, self._side(st.kalshi), self._side(st.poly))
        # feed strategies; on a NEW opportunity, act on it ONCE (log now; ordering
        # later). The per-pair latch makes each opportunity fire a single time and
        # not re-fire until its edge disappears — so a standing edge isn't spammed.
        for strat in self.strategies:
            strat.observe(st, recv_ts)
            opp = strat.evaluate(st, recv_ts)
            key = (pair, strat.kind)
            if opp is None:
                self._fired.discard(key)   # edge gone -> re-arm this pair
                continue
            if key in self._fired:
                continue                   # already acted on this standing edge
            # New opportunity. Latch BEFORE acting so nothing re-enters this pair,
            # then run the whole operation to completion.
            self._fired.add(key)
            self._act(strat, st, opp)

    def _act(self, strat, st, opp):
        """Log the opportunity + full snapshot, then kick off the two-leg dry-run."""
        olog.info("%s pair=%s | %s", strat.kind.upper(), opp.pair, opp.label)
        olog.info("   KALSHI %s", _fmt_book(st.kalshi))
        olog.info("   POLY   %s", _fmt_book(st.poly))
        self._schedule_sim(opp)

    # --- two-leg dry-run simulation (read-only; the pre-trading "ultimate test") ---
    def _schedule_sim(self, opp):
        """Run the both-legs API dry-run as a background task so the OTHER pairs'
        feeds keep streaming during the (Poly-then-Kalshi) API round trips. The
        per-pair latch + in-flight guard prevent overlapping/duplicate sims."""
        if not opp.plan:
            return
        key = (opp.pair, "sim")
        if key in self._sim_inflight:
            return
        try:
            task = asyncio.create_task(self._sim_both_legs(opp))
        except RuntimeError:
            return  # no running loop (e.g. a unit test driving _ingest directly)
        self._sim_inflight.add(key)
        self._sim_tasks.add(task)
        task.add_done_callback(lambda t: self._sim_done(key, t))

    def _sim_done(self, key, task):
        """Clear the guards; surface an unexpected crash as a clean one-liner (kept
        distinct from SUCCESS/CANCEL/FAIL so it never skews the success-rate stats)."""
        self._sim_tasks.discard(task)
        self._sim_inflight.discard(key)
        if not task.cancelled() and task.exception() is not None:
            olog.info("  RESULT pair=%s: ERROR (sim crashed: %s)", key[0], task.exception())

    def _poly_client(self):
        if self._poly_api is None:
            from polymarket_us import AsyncPolymarketUS
            kw = {"key_id": self.poly_creds.key_id, "secret_key": self.poly_creds.secret_key}
            if self.poly_creds.api_base_url:
                kw["api_base_url"] = self.poly_creds.api_base_url
            self._poly_api = AsyncPolymarketUS(**kw)
        return self._poly_api

    async def _fetch_poly_book(self, slug):
        """REST order book for a Poly slug -> (bids, asks) as [(prob, qty)]. The
        response nests the book under `marketData` (bids/offers as [{px,qty}]),
        exactly like the WS market_data message _on_full parses."""
        book = await self._poly_client().markets.book(slug)
        md = book.get("marketData", book) or {}

        def levels(raw):
            out = [(_poly_px(l.get("px")), _poly_qty(l.get("qty"))) for l in (raw or [])]
            return [(p, q) for p, q in out if p is not None and (q or 0) > 0]
        return levels(md.get("bids")), levels(md.get("offers"))

    async def _fetch_kalshi_orderbook(self, ticker):
        """Public REST order book for a Kalshi ticker -> (yes, no) raw level lists."""
        import httpx
        base = KALSHI_REST.get(self.kalshi_creds.env, KALSHI_REST["prod"])
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get(f"{base}/markets/{ticker}/orderbook")
            r.raise_for_status()
            obj = r.json()
        ob = obj.get("orderbook_fp") or obj.get("orderbook") or {}
        return (ob.get("yes_dollars") or ob.get("yes"),
                ob.get("no_dollars") or ob.get("no"))

    async def _sim_both_legs(self, opp):
        """Dry-run BOTH legs through the REST API (read-only, nothing ordered):
        1. fetch Poly's book (first leg), print it + cross-check vs the WS feed,
           and 'pretend fill' what's buyable at our limit;
        2. fetch Kalshi's book (second leg), print + cross-check;
        3. SUCCESS iff Kalshi can still absorb the Poly fill. The sequential API
           calls' real latency is the realistic inter-leg gap."""
        pair, plan = opp.pair, opp.plan
        p_side, p_limit = plan["poly_side"], plan["poly_limit"]
        k_side, want, k_limit = plan["kalshi_side"], plan["kalshi_shares"], plan["kalshi_limit"]
        olog.info("SIM pair=%s ===== dry-run both legs (read-only) =====", pair)

        # --- LEG 1: Poly (first). Fetch failure OR no fillable depth => CANCEL:
        #     we never place the second leg, so there is no exposure. ---
        t0 = time.monotonic()
        try:
            p_bids, p_asks = await self._fetch_poly_book(self.pair_poly_slug.get(pair))
        except Exception as e:  # noqa: BLE001
            olog.info("  RESULT pair=%s: CANCEL (first leg fetch failed: %s)", pair, e)
            return
        p_ms = (time.monotonic() - t0) * 1e3
        p_bids, p_asks = _apply_invert(p_bids, p_asks, self.invert.get((pair, "poly")))
        ab, aa = _top(p_bids, p_asks)
        feed = self.states[pair].poly
        fb, fa = (feed.bid, feed.ask) if feed else (None, None)
        avail = _avail_at(_buy_ladder(p_bids, p_asks, p_side), p_limit)
        filled = min(want, avail)
        olog.info("  LEG1 POLY  %-10s API Y[%s/%s] vs feed Y[%s/%s]%s (%.0fms)",
                  p_side, _f(ab), _f(aa), _f(fb), _f(fa), _mismatch(ab, aa, fb, fa), p_ms)
        olog.info("       want %.0f @<=%.3f -> API depth %.0f -> pretend FILLED %.0f",
                  want, p_limit or 0.0, avail, filled)
        if filled <= 0:
            olog.info("  RESULT pair=%s: CANCEL (first leg unfilled @<=%.3f; no exposure) | want=%.0f",
                      pair, p_limit or 0.0, want)
            return

        # --- LEG 2: Kalshi (second). We're now 'exposed' on Poly, so a fetch
        #     failure OR insufficient depth to cover the fill => FAIL (naked). ---
        t1 = time.monotonic()
        try:
            yes, no = await self._fetch_kalshi_orderbook(self.pair_kalshi_ticker.get(pair))
        except Exception as e:  # noqa: BLE001
            olog.info("  RESULT pair=%s: FAIL (second leg fetch failed after poly fill %.0f: %s)",
                      pair, filled, e)
            return
        k_ms = (time.monotonic() - t1) * 1e3
        kb = _Book()
        kb.snapshot(yes, no)
        k_bids, k_asks = kb.levels()
        k_bids, k_asks = _apply_invert(k_bids, k_asks, self.invert.get((pair, "kalshi")))
        ab, aa = _top(k_bids, k_asks)
        kfeed = self.states[pair].kalshi
        fb, fa = (kfeed.bid, kfeed.ask) if kfeed else (None, None)
        k_avail = _avail_at(_buy_ladder(k_bids, k_asks, k_side), k_limit)
        olog.info("  LEG2 KALSHI %-9s API Y[%s/%s] vs feed Y[%s/%s]%s (%.0fms, gap=%.0fms)",
                  k_side, _f(ab), _f(aa), _f(fb), _f(fa), _mismatch(ab, aa, fb, fa),
                  k_ms, (time.monotonic() - t0) * 1e3)
        olog.info("       need >=%.0f @<=%.3f -> API depth %.0f", filled, k_limit or 0.0, k_avail)

        # --- RESULT: SUCCESS (both legs) vs FAIL (second leg short). ---
        status = "SUCCESS" if k_avail >= filled else "FAIL (second leg short)"
        olog.info("  RESULT pair=%s: %s | poly_filled=%.0f kalshi_avail=%.0f",
                  pair, status, filled, k_avail)

    # --- live odds print (Y = outcome, N = inverse = 1 - Y) ---
    @staticmethod
    def _ts(recv_ts: float) -> str:
        return time.strftime("%H:%M:%S", time.localtime(recv_ts)) + f".{int((recv_ts % 1) * 1000):03d}"

    @staticmethod
    def _side(bt) -> str:
        def f(v):
            return f"{v:.3f}" if v is not None else "  -  "
        if bt is None:
            return f"Y[{f(None)}/{f(None)}] N[{f(None)}/{f(None)}]"
        n_bid = None if bt.ask is None else 1.0 - bt.ask
        n_ask = None if bt.bid is None else 1.0 - bt.bid
        return f"Y[{f(bt.bid)}/{f(bt.ask)}] N[{f(n_bid)}/{f(n_ask)}]"

    def _print_update(self, venue: str, pair: str, recv_ts: float):
        st = self.states[pair]
        arrow = ">>" if venue == "kalshi" else "  "
        print(f"{self._ts(recv_ts)} #{self._n:<6d} {arrow}{venue:6s} {pair:14s} "
              f"| K {self._side(st.kalshi)} | P {self._side(st.poly)}",
              flush=True)

    # --- lifecycle ---
    async def run(self, duration_s: float | None):
        tasks = []
        if self.poly_enabled:
            slugs = [p.poly_market_slug for p in self.config.pairs]
            poly = PolyUSClient(self.poly_creds.key_id, self.poly_creds.secret_key,
                                slugs, self._on_poly_top,
                                api_base_url=self.poly_creds.api_base_url)
            tasks.append(("poly", poly, asyncio.create_task(poly.run())))
        else:
            log.warning("poly disabled (missing Polymarket US creds or --kalshi-only)")
        if self.kalshi_enabled:
            pk = resolve_private_key(self.kalshi_creds.private_key_pem,
                                     self.kalshi_creds.private_key_path)
            tickers = [p.kalshi_market_ticker for p in self.config.pairs]
            kal = KalshiClient(self.kalshi_creds.env, self.kalshi_creds.access_key, pk,
                               tickers, self._on_kalshi_top)
            tasks.append(("kalshi", kal, asyncio.create_task(kal.run())))
        else:
            log.warning("kalshi disabled (missing creds or --poly-only)")

        if not tasks:
            log.error("no venues enabled; nothing to do")
            return

        try:
            if duration_s:
                await asyncio.sleep(duration_s)
            else:
                await asyncio.gather(*[t for _, _, t in tasks])
        except asyncio.CancelledError:
            pass
        finally:
            for _, client, task in tasks:
                client.stop()
                task.cancel()
            for t in list(self._sim_tasks):
                t.cancel()
            await asyncio.gather(*[t for _, _, t in tasks], *self._sim_tasks,
                                 return_exceptions=True)
            if self._poly_api is not None:
                with contextlib.suppress(Exception):
                    await self._poly_api.close()
            log.info("stopped")
