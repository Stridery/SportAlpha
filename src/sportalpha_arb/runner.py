"""Runner: wires venue clients -> shared PairState -> live console. No strategy,
no disk — just streams both venues' bid/ask (outcome Y and inverse N) in real
time for live testing.

Single event loop, single process => one clock stamps every event, so the
recv_ts on Kalshi and Polymarket US ticks are directly comparable.
"""
from __future__ import annotations

import asyncio
import logging
import time

from .config import AppConfig, KalshiCreds, PolyUSCreds
from .events import BookTop, PairState
from .kalshi_auth import resolve_private_key
from .kalshi_ws import KalshiClient
from .poly_us_ws import PolyUSClient
from .strategy import HedgeArb

log = logging.getLogger("runner")
olog = logging.getLogger("opp")   # opportunity records (with the full snapshot)


def _fmt_book(bt) -> str:
    """Full ladder dump for one venue, best price first."""
    if bt is None:
        return "None"
    bids = sorted(bt.bids, key=lambda x: -x[0])
    asks = sorted(bt.asks, key=lambda x: x[0])
    def f(levels):
        return "[" + ", ".join(f"{pr:.3f}x{s:.0f}" for pr, s in levels) + "]"
    return f"bids={f(bids)} asks={f(asks)}"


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
        # per (pair, venue) invert flag: if set, use 1-price so the leg represents `outcome`
        self.invert = {}
        for p in config.pairs:
            self.invert[(p.name, "kalshi")] = p.kalshi_invert
            self.invert[(p.name, "poly")] = p.poly_invert
        self.strategies = [HedgeArb(max_cost=config.max_cost)]
        self._last_opp: dict = {}     # (pair, kind) -> last logged label (dedup)
        self._log_mapping(config)
        log.info("strategy: hedge (fire when both legs cost < %.2f)", config.max_cost)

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
        # feed strategies; on a NEW opportunity state, log it + the FULL snapshot
        # of both venues' books (deduped so an unchanged opp isn't re-logged).
        st = self.states[pair]
        for strat in self.strategies:
            strat.observe(st, recv_ts)
            opp = strat.evaluate(st, recv_ts)
            key = (pair, strat.kind)
            if opp is None:
                self._last_opp.pop(key, None)
                continue
            if self._last_opp.get(key) == opp.label:
                continue   # same opportunity already logged; wait for it to change
            self._last_opp[key] = opp.label
            olog.info("%s pair=%s | %s", strat.kind.upper(), pair, opp.label)
            olog.info("   KALSHI %s", _fmt_book(st.kalshi))
            olog.info("   POLY   %s", _fmt_book(st.poly))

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
            await asyncio.gather(*[t for _, _, t in tasks], return_exceptions=True)
            log.info("stopped")
