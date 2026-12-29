#!/usr/bin/env python3
"""Stateless 24/7 ESPN-anchored wide-spread trading bot (Kalshi + Polymarket US).

Zero local persistence (no SQLite, no state.json, no ledger.csv) — every tick
reconciles directly against live exchange balances, open orders, positions, and
multi-level order books (Poly US via parallel WebSocket snapshots), anchored to
in-memory ESPN probabilities (DraftKings vig-free odds -> ESPN Predictor).

Loops:
  - Fast tick  (--fast-interval 10s):  2% spread-converged exits, pre-kickoff
                                       force exits, and active IOC TAKE (with live
                                       single-game ESPN refresh before firing).
  - Quote cycle (--interval 60s):      Full ESPN-anchored Maker quoting/chasing,
                                       active TAKE, and exits across all tracked markets.
  - Discovery  (--scan-interval 1800s): Refresh mainstream ESPN-anchored watchlist
                                       and ESPN schedules.

  python scripts/run_bot.py --dry-run --once      # safe single-cycle test
  python scripts/run_bot.py --dry-run             # paper-log loop
  python scripts/run_bot.py                       # live trading (10s / 60s / 30m)
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import fcntl
import os
import signal
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_SCRIPTS)
sys.path.insert(0, os.path.join(_REPO, "src"))
sys.path.insert(0, _SCRIPTS)

import wide_spread as ws  # noqa: E402
from sportalpha_arb.espn_anchor import ANCHORED_LEAGUES, ESPNAnchor, FairQuote, SOCCER_LEAGUES  # noqa: E402
from sportalpha_arb.exec_types import Book, MarketMeta, OpenOrder, Position, sibling_bounds  # noqa: E402
from sportalpha_arb.kalshi_exec import KalshiExec, kalshi_kickoff  # noqa: E402
from sportalpha_arb.poly_exec import PolyExec  # noqa: E402
from sportalpha_arb.strategy import (  # noqa: E402
    Action,
    StrategyConfig,
    TakePlan,
    _pos_cost,
    decide_exit,
    decide_market,
    decide_take,
)

_STOP = False
_IOC_COOLDOWN_SEC = 15.0
_KALSHI_FAST_TAKE_CAP = 25   # max Kalshi candidates polled in 10s fast tick (REST throttle friendly)


def _on_signal(signum, _frame):
    global _STOP
    _STOP = True
    _log(f"signal {signum} received; stopping after current step...")


def _log(msg: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
    print(f"[{now}] {msg}", flush=True)


def _sleep_interruptible(seconds: float) -> None:
    end = time.monotonic() + seconds
    while not _STOP and time.monotonic() < end:
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))


def _scan_args(args) -> SimpleNamespace:
    return SimpleNamespace(
        venue=args.venue,
        min_spread=args.min_spread,
        min_level_size=args.min_level_size,
        min_volume=0.0,
        min_price=args.min_price,
        max_price=args.max_price,
        max_last_drop=0.0,
        min_hours=args.min_open_hours,
        max_hours=args.max_hours,
        kalshi_categories=ws.KALSHI_CATS,
        poly_categories=ws.POLY_CATS,
        sports=ws.SPORTS,
        all_leagues=False,
        include_futures=False,
        allow_untraded=True,
        kalshi_max_pages=300,
        poly_max_scan=200000,
        ws_timeout=30,
        no_dedup=True,
        out=None,
    )


def _discover(
    execs: dict,
    espn: ESPNAnchor,
    args,
) -> tuple[dict[str, dict[str, MarketMeta]], dict[str, dict[str, FairQuote]]]:
    """Run full venue scan + ESPN anchor resolution. Strictly keeps ONLY anchored mainstream markets."""
    sargs = _scan_args(args)
    found: dict[str, dict[str, MarketMeta]] = {v: {} for v in execs}
    fairs: dict[str, dict[str, FairQuote]] = {v: {} for v in execs}
    quiet = lambda *a: None  # noqa: E731

    t_espn = time.monotonic()
    n_tw, n_soc = espn.refresh_schedules(force=False)
    _log(f"espn schedule: {n_tw} two-way, {n_soc} soccer events ({time.monotonic() - t_espn:.1f}s)")

    if "kalshi" in execs:
        t0 = time.monotonic()
        try:
            krows = ws.kalshi_rows(sargs, quiet)
            raw_metas = [
                MarketMeta(
                    venue="kalshi", key=r.key, league=r.league, game=r.game,
                    kickoff=kalshi_kickoff(r.event_time), last=r.last,
                    volume_total=r.volume_total or 0.0, siblings=list(r.siblings),
                    sport=r.sub, game_key=r.game_key,
                    yes_team=r.yes_team, no_team=r.no_team,
                    yes_abbr=r.yes_abbr, no_abbr=r.no_abbr,
                    is_draw=r.is_draw, is_two_way_split=r.is_two_way_split,
                )
                for r in krows if r.league in ANCHORED_LEAGUES
            ]
            resolved = espn.resolve_batch(raw_metas, allow_fetch_summary=True)
            for m in raw_metas:
                fq = resolved.get(m.key)
                if fq is not None:
                    found["kalshi"][m.key] = m
                    fairs["kalshi"][m.key] = fq
            n_dk = sum(1 for fq in fairs["kalshi"].values() if fq.source == "dk")
            n_pr = len(fairs["kalshi"]) - n_dk
            _log(f"scan kalshi: {len(krows)} raw -> {len(found['kalshi'])} ESPN-anchored "
                 f"(dk={n_dk}, pred={n_pr}) in {time.monotonic() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            _log(f"scan kalshi FAILED: {e}")

    if "poly" in execs:
        t0 = time.monotonic()
        try:
            prows = ws.poly_rows(execs["poly"].cli, sargs, quiet)
            raw_metas = [
                MarketMeta(
                    venue="poly", key=r.key, league=r.league, game=r.game,
                    kickoff=r.event_time, last=r.last,
                    volume_total=r.volume_total or 0.0, siblings=list(r.siblings),
                    sport=r.sub, game_key=r.game_key,
                    yes_team=r.yes_team, no_team=r.no_team,
                    yes_abbr=r.yes_abbr, no_abbr=r.no_abbr,
                    is_draw=r.is_draw, is_two_way_split=False,
                )
                for r in prows if r.league in ANCHORED_LEAGUES
            ]
            resolved = espn.resolve_batch(raw_metas, allow_fetch_summary=True)
            for m in raw_metas:
                fq = resolved.get(m.key)
                if fq is not None:
                    found["poly"][m.key] = m
                    fairs["poly"][m.key] = fq
            n_dk = sum(1 for fq in fairs["poly"].values() if fq.source == "dk")
            n_pr = len(fairs["poly"]) - n_dk
            _log(f"scan poly: {len(prows)} raw -> {len(found['poly'])} ESPN-anchored "
                 f"(dk={n_dk}, pred={n_pr}) in {time.monotonic() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            _log(f"scan poly FAILED: {e}")

    return found, fairs


def _is_sports_position(venue: str, key: str) -> bool:
    """Guardrail so stateless restarts only manage moneyline game positions (never manual props/spreads)."""
    if venue == "poly":
        parts = key.split("-")
        code = parts[1] if len(parts) > 1 else ""
        if code not in ws._POLY_LEAGUE:
            return False
        prefix = parts[0].lower() if parts else ""
        low = key.lower()
        return prefix in ("aec", "atc", "asc") and not any(
            tok in low for tok in ("-spread", "-total", "-over", "-under", "-prop", "-1h", "-2h", "-1q", "-btts", "advance")
        )
    up = key.upper()
    series = up.split("-", 1)[0]
    return series.startswith("KX") and series.endswith(("GAME", "MATCH")) and "ADVANCE" not in up


def _execute_action(ex, act: Action, dry_run: bool) -> bool:
    tag = "[DRY-RUN] " if dry_run else ""
    if act.kind == "warn":
        _log(f"{tag}{ex.venue} WARN {act.market_key} qty={act.qty} ({act.reason})")
        return False
    if act.kind == "cancel" and act.order is not None:
        _log(f"{tag}{ex.venue} CANCEL {act.market_key} id={act.order.order_id[:10]} "
             f"px={act.order.price:.2f} qty={act.order.remaining_qty:g} ({act.reason})")
        if not dry_run:
            ex.cancel_order(act.order)
        return True
    if act.kind == "sell_yes_ioc":
        _log(f"{tag}{ex.venue} SELL_YES_IOC {act.market_key} px={act.price:.2f} "
             f"qty={act.qty:g} ({act.reason})")
        if not dry_run:
            ex.sell_yes_ioc(act.market_key, act.price, act.qty)
        return True
    if act.kind == "sell_no_ioc":
        _log(f"{tag}{ex.venue} SELL_NO_IOC {act.market_key} yes_ask={act.price:.2f} "
             f"(no_px={1 - act.price:.2f}) qty={act.qty:g} ({act.reason})")
        if not dry_run:
            ex.sell_no_ioc(act.market_key, act.price, act.qty)
        return True
    if act.kind == "take_yes_ioc":
        _log(f"{tag}{ex.venue} TAKE_YES_IOC {act.market_key} px={act.price:.2f} "
             f"qty={act.qty:g} (${act.price * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.buy_yes_ioc(act.market_key, act.price, act.qty)
        return True
    if act.kind == "take_no_ioc":
        no_px = round(1.0 - act.price, 4)
        _log(f"{tag}{ex.venue} TAKE_NO_IOC {act.market_key} yes_px={act.price:.2f} "
             f"(no_px={no_px:.2f}) qty={act.qty:g} (${no_px * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.buy_no_ioc(act.market_key, act.price, act.qty)
        return True
    if act.kind == "modify_buy" and act.order is not None:
        _log(f"{tag}{ex.venue} MODIFY_{act.order.side.upper()} {act.market_key} id={act.order.order_id[:10]} "
             f"px={act.price:.2f} qty={act.qty:g} ({act.reason})")
        if not dry_run:
            ex.modify_buy(act.order, act.price, act.qty)
        return True
    if act.kind == "place_buy_yes":
        _log(f"{tag}{ex.venue} PLACE_BUY_YES {act.market_key} px={act.price:.2f} "
             f"qty={act.qty:g} (${act.price * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.place_buy_yes(act.market_key, act.price, act.qty)
        return True
    if act.kind == "place_buy_no":
        no_px = round(1.0 - act.price, 4)
        _log(f"{tag}{ex.venue} PLACE_BUY_NO {act.market_key} yes_ask={act.price:.2f} "
             f"(no_px={no_px:.2f}) qty={act.qty:g} (${no_px * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.place_buy_no(act.market_key, act.price, act.qty)
        return True
    if act.kind == "place_sell_yes":
        _log(f"{tag}{ex.venue} PLACE_SELL_YES {act.market_key} px={act.price:.2f} "
             f"qty={act.qty:g} (${act.price * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.place_sell_yes(act.market_key, act.price, act.qty)
        return True
    if act.kind == "place_sell_no":
        no_px = round(1.0 - act.price, 4)
        _log(f"{tag}{ex.venue} PLACE_SELL_NO {act.market_key} yes_bid={act.price:.2f} "
             f"(no_px={no_px:.2f}) qty={act.qty:g} (${no_px * act.qty:.2f}) ({act.reason})")
        if not dry_run:
            ex.place_sell_no(act.market_key, act.price, act.qty)
        return True
    if act.kind == "modify_sell" and act.order is not None:
        _log(f"{tag}{ex.venue} MODIFY_{act.order.side.upper()} {act.market_key} id={act.order.order_id[:10]} "
             f"px={act.price:.2f} qty={act.qty:g} ({act.reason})")
        if not dry_run:
            ex.modify_sell(act.order, act.price, act.qty)
        return True
    return False


def _calc_sibling_bounds(
    key: str,
    siblings_map: dict[str, list[str]],
    books: dict[str, Book],
    orders_by_key: dict[str, list[OpenOrder]],
    min_sz: float,
) -> tuple[float | None, float | None]:
    sib_keys = siblings_map.get(key, [])
    if not sib_keys:
        return None, None
    sib_qs = []
    for sk in sib_keys:
        sb = books.get(sk)
        if sb is not None:
            clean_sb = sb.without_orders(orders_by_key.get(sk, []))
            sib_qs.append((clean_sb.best_bid(min_sz)[0], clean_sb.best_ask(min_sz)[0]))
    return sibling_bounds(sib_qs, complete=(len(sib_qs) == len(sib_keys)))


def _calc_game_pos_usd(
    key: str,
    meta: MarketMeta | None,
    managed_pos: dict[str, Position],
    books: dict[str, Book],
    siblings_map: dict[str, list[str]],
) -> float:
    """Sum position USD cost across the market and (on Kalshi 2-way split) its sibling."""
    bk = books.get(key) or Book()
    tot = _pos_cost(managed_pos.get(key), bk)
    if meta is not None and meta.is_two_way_split:
        for sk in siblings_map.get(key, []):
            tot += _pos_cost(managed_pos.get(sk), books.get(sk) or Book())
    return tot


def _run_takes_phase(
    ex,
    keys: list[str],
    candidates: dict[str, MarketMeta],
    fairs: dict[str, FairQuote],
    kickoffs: dict[str, datetime],
    siblings_map: dict[str, list[str]],
    books: dict[str, Book],
    managed_pos: dict[str, Position],
    orders_by_key: dict[str, list[OpenOrder]],
    buying_power: float,
    espn: ESPNAnchor,
    cfg: StrategyConfig,
    ioc_cooldown: dict[tuple[str, str], float],
    now: datetime,
    now_mono: float,
    dry_run: bool,
) -> tuple[float, int, set[str]]:
    """Scan keys for active TAKE opportunities, refresh live ESPN before firing, execute IOC."""
    if not cfg.enable_take:
        return buying_power, 0, set()

    # Step 1: Identify & rank TAKE candidates by expected USD edge
    plans: list[tuple[str, TakePlan, float | None, float | None, float]] = []
    for key in keys:
        if _STOP:
            break
        bk = books.get(key)
        meta = candidates.get(key)
        fq = fairs.get(key)
        if bk is None or meta is None or fq is None:
            continue
        ko = kickoffs.get(key)
        hours = (ko - now).total_seconds() / 3600.0 if ko else None
        in_cd = (now_mono - ioc_cooldown.get((ex.venue, key), -1e9)) < _IOC_COOLDOWN_SEC
        syn_bid, syn_ask = _calc_sibling_bounds(key, siblings_map, books, orders_by_key, cfg.min_level_size)
        g_usd = _calc_game_pos_usd(key, meta, managed_pos, books, siblings_map)
        plan = decide_take(
            market_key=key,
            hours_to_kickoff=hours,
            book=bk,
            pos=managed_pos.get(key),
            open_orders=orders_by_key.get(key, []),
            buying_power=buying_power,
            fair=fq,
            cfg=cfg,
            syn_bid=syn_bid,
            syn_ask=syn_ask,
            game_pos_usd=g_usd,
            in_ioc_cooldown=in_cd,
        )
        if plan is not None:
            plans.append((key, plan, syn_bid, syn_ask, g_usd))

    if not plans:
        return buying_power, 0, set()

    plans.sort(key=lambda item: -item[1].expected_gain)
    n_actions = 0
    taken_keys: set[str] = set()

    for key, _, syn_bid, syn_ask, g_usd in plans:
        if _STOP or buying_power < 1.0:
            break
        meta = candidates[key]
        bk = books[key]
        ko = kickoffs.get(key)
        hours = (ko - now).total_seconds() / 3600.0 if ko else None

        # Step 2: Mandatory live single-game ESPN refresh right before firing IOC!
        live_fq = espn.refresh_live(meta)
        if live_fq is None or live_fq.jump_blocked:
            _log(f"{ex.venue} TAKE skipped after live ESPN refresh: {key} (fair={live_fq})")
            continue
        fairs[key] = live_fq

        # Re-verify TAKE with fresh live fair & remaining buying_power
        plan = decide_take(
            market_key=key,
            hours_to_kickoff=hours,
            book=bk,
            pos=managed_pos.get(key),
            open_orders=orders_by_key.get(key, []),
            buying_power=buying_power,
            fair=live_fq,
            cfg=cfg,
            syn_bid=syn_bid,
            syn_ask=syn_ask,
            game_pos_usd=g_usd,
            in_ioc_cooldown=False,
        )
        if plan is None:
            _log(f"{ex.venue} TAKE aborted after live ESPN refresh: {key} new_fair={live_fq.prob_yes:.3f}")
            continue

        # Cancel own resting bot buys in this market first so margin isn't double-counted
        bot_buys = [o for o in orders_by_key.get(key, []) if o.side in ("buy_yes", "buy_no") and o.is_bot]
        for o in bot_buys:
            try:
                if _execute_action(ex, Action("cancel", key, "taking_in_market", order=o), dry_run):
                    n_actions += 1
            except Exception as e:  # noqa: BLE001
                _log(f"{ex.venue} ERROR cancel before take {key}: {e}")

        kind = "take_yes_ioc" if plan.side == "yes" else "take_no_ioc"
        reason = (
            f"fair={plan.fair_side:.2f}[{plan.source}],disc={plan.fair_side - plan.side_price:.2f},"
            f"edge=${plan.expected_gain:.2f},offers=[{plan.summary}]"
        )
        act = Action(kind, key, reason, price=plan.yes_price, qty=plan.qty)
        try:
            if _execute_action(ex, act, dry_run):
                n_actions += 1
                taken_keys.add(key)
                ioc_cooldown[(ex.venue, key)] = time.monotonic()
                buying_power = max(0.0, buying_power - plan.side_price * plan.qty)
        except Exception as e:  # noqa: BLE001
            _log(f"{ex.venue} ERROR {kind} {key}: {e}")

    return buying_power, n_actions, taken_keys


def _run_venue_tick(
    ex,
    candidates: dict[str, MarketMeta],
    fairs: dict[str, FairQuote],
    kickoffs: dict[str, datetime],
    siblings_map: dict[str, list[str]],
    espn: ESPNAnchor,
    cfg: StrategyConfig,
    ignore: set[str],
    ioc_cooldown: dict[tuple[str, str], float],
    step_up_ts: dict[tuple[str, str, str], float],
    dry_run: bool,
    fast_only: bool = False,
) -> None:
    """Run either a 10s Fast Tick (Exits + Active TAKE) or a 60s full Quote Cycle."""
    now = datetime.now(timezone.utc)
    now_ts = time.time()
    now_mono = time.monotonic()

    buying_power = ex.get_buying_power()
    open_orders = ex.get_open_orders()
    positions = ex.get_positions(open_orders)

    orders_by_key: dict[str, list[OpenOrder]] = {}
    for o in open_orders:
        orders_by_key.setdefault(o.market_key, []).append(o)

    managed_pos = {
        k: p for k, p in positions.items()
        if k not in ignore and (k in candidates or _is_sports_position(ex.venue, k))
    }
    bot_order_keys = {o.market_key for o in open_orders if o.is_bot and o.market_key not in ignore}
    cand_keys = {k for k in candidates if k not in ignore}

    for k, m in candidates.items():
        if m.kickoff is not None:
            kickoffs[k] = m.kickoff
        if m.siblings:
            siblings_map[k] = m.siblings

    def _sort_priority(k: str):
        has_pos = 0 if k in managed_pos else 1
        has_ord = 0 if k in bot_order_keys else 1
        ko = kickoffs.get(k)
        h = (ko - now).total_seconds() / 3600.0 if ko else 1e9
        vol = candidates[k].volume_total if k in candidates else 0.0
        return (has_pos, has_ord, h, -vol)

    if fast_only:
        # 10s Fast Tick: watch all held positions + TAKE candidates
        if ex.venue == "poly":
            # Poly WS snapshots pull 1,000 slugs in ~1-2s -> watch ALL anchored candidates + positions!
            take_watch = sorted(cand_keys, key=_sort_priority)
        else:
            # Kalshi REST is throttled -> watch all positions + top N soonest candidates in fast tick
            take_watch = sorted(cand_keys, key=_sort_priority)[:_KALSHI_FAST_TAKE_CAP]
        tracked = list(dict.fromkeys(sorted(managed_pos) + take_watch))
        if not tracked:
            return
    else:
        tracked = sorted(set(managed_pos) | bot_order_keys | cand_keys, key=_sort_priority)
        _log(f"{ex.venue} cycle: bp=${buying_power:.2f} pos={len(managed_pos)} "
             f"open_orders={len(open_orders)} anchored_cands={len(cand_keys)}")
        if not tracked:
            return

    missing_ko = [k for k in tracked if k not in kickoffs]
    if missing_ko:
        kickoffs.update(ex.get_kickoffs(missing_ko))

    book_keys = list(dict.fromkeys(
        tracked + [s for k in tracked for s in siblings_map.get(k, [])]
    ))
    cached_last = {k: m.last for k, m in candidates.items()}
    books = ex.get_books(book_keys, cached_last)

    n_actions = 0
    handled_keys: set[str] = set()

    # Step 1: Exits on held positions FIRST (frees cash immediately!)
    for key in sorted(managed_pos):
        if _STOP:
            break
        bk = books.get(key)
        if bk is None:
            continue
        ko = kickoffs.get(key)
        hours = (ko - now).total_seconds() / 3600.0 if ko else None
        in_cd = (now_mono - ioc_cooldown.get((ex.venue, key), -1e9)) < _IOC_COOLDOWN_SEC
        actions, handled = decide_exit(
            market_key=key,
            hours_to_kickoff=hours,
            book=bk,
            pos=managed_pos.get(key),
            open_orders=orders_by_key.get(key, []),
            cfg=cfg,
            in_ioc_cooldown=in_cd,
        )
        if handled:
            handled_keys.add(key)
        canceled_sell = False
        for act in actions:
            try:
                if act.kind in ("sell_yes_ioc", "sell_no_ioc") and canceled_sell and not dry_run:
                    time.sleep(0.25)  # brief settle so exchange unlocks shares from canceled resting sell
                if _execute_action(ex, act, dry_run):
                    n_actions += 1
                    if act.kind == "cancel" and act.order and act.order.side in ("sell_yes", "sell_no"):
                        canceled_sell = True
                    if act.kind in ("sell_yes_ioc", "sell_no_ioc"):
                        ioc_cooldown[(ex.venue, key)] = time.monotonic()
            except Exception as e:  # noqa: BLE001
                _log(f"{ex.venue} ERROR {act.kind} {key}: {e}")

    # Step 2: Active TAKE (both 10s Fast Tick and 60s Quote Cycle)
    take_pool = [k for k in tracked if k not in handled_keys and k in candidates]
    buying_power, n_takes, taken_keys = _run_takes_phase(
        ex=ex,
        keys=take_pool,
        candidates=candidates,
        fairs=fairs,
        kickoffs=kickoffs,
        siblings_map=siblings_map,
        books=books,
        managed_pos=managed_pos,
        orders_by_key=orders_by_key,
        buying_power=buying_power,
        espn=espn,
        cfg=cfg,
        ioc_cooldown=ioc_cooldown,
        now=now,
        now_mono=now_mono,
        dry_run=dry_run,
    )
    n_actions += n_takes

    if fast_only:
        if n_actions > 0:
            _log(f"{ex.venue} fast-tick: {n_actions} action(s) (takes={len(taken_keys)})")
        return

    # Step 3 (60s Quote Cycle only): ESPN-anchored Maker quoting, chasing & cancels
    for key in tracked:
        if _STOP or key in handled_keys or key in taken_keys:
            continue
        bk = books.get(key)
        if bk is None:
            continue
        meta = candidates.get(key)
        fq = fairs.get(key)
        ko = kickoffs.get(key)
        hours = (ko - now).total_seconds() / 3600.0 if ko else None
        in_cd = (now_mono - ioc_cooldown.get((ex.venue, key), -1e9)) < _IOC_COOLDOWN_SEC
        syn_bid, syn_ask = _calc_sibling_bounds(key, siblings_map, books, orders_by_key, cfg.min_level_size)
        g_usd = _calc_game_pos_usd(key, meta, managed_pos, books, siblings_map)
        is_soccer = (meta.league in SOCCER_LEAGUES) if meta is not None else False
        is_two_way_split = meta.is_two_way_split if meta is not None else False

        actions = decide_market(
            market_key=key,
            hours_to_kickoff=hours,
            book=bk,
            pos=managed_pos.get(key),
            open_orders=orders_by_key.get(key, []),
            buying_power=buying_power,
            cfg=cfg,
            is_candidate=(key in cand_keys),
            fair=fq,
            is_soccer=is_soccer,
            is_two_way_split=is_two_way_split,
            reserves_cash=ex.reserves_cash,
            syn_bid=syn_bid,
            syn_ask=syn_ask,
            game_pos_usd=g_usd,
            now_ts=now_ts,
            yes_step_up_ts=step_up_ts.get((ex.venue, key, "yes"), 0.0),
            no_step_up_ts=step_up_ts.get((ex.venue, key, "no"), 0.0),
            in_ioc_cooldown=in_cd,
        )
        for act in actions:
            try:
                did = _execute_action(ex, act, dry_run)
                if did:
                    n_actions += 1
                    if act.step_up_side in ("yes", "no"):
                        step_up_ts[(ex.venue, key, act.step_up_side)] = now_ts
                    if ex.reserves_cash and act.price and act.qty:
                        if act.kind == "place_buy_yes":
                            buying_power = max(0.0, buying_power - act.price * act.qty)
                        elif act.kind == "place_buy_no":
                            buying_power = max(0.0, buying_power - (1.0 - act.price) * act.qty)
            except Exception as e:  # noqa: BLE001
                _log(f"{ex.venue} ERROR {act.kind} {key}: {e}")

    _log(f"{ex.venue} cycle done: {n_actions} action(s)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venue", choices=["kalshi", "poly", "both"], default="both")
    ap.add_argument("--dry-run", action="store_true", help="log intended actions without placing/canceling orders")
    ap.add_argument("--once", action="store_true", help="run a single full discovery + quote cycle and exit")
    ap.add_argument("--fast-interval", type=int, default=30, help="fast EXIT/TAKE loop seconds (default 30s)")
    ap.add_argument("--interval", type=int, default=120, help="full quote cycle seconds (default 120s)")
    ap.add_argument("--scan-interval", type=int, default=1800, help="full discovery & ESPN scan seconds (default 1800s)")
    ap.add_argument("--slice-notional", type=float, default=20.0, help="USD per maker buy order slice on Poly (default 20)")
    ap.add_argument("--max-market-notional", type=float, default=50.0, help="max USD position per market/game on Poly (default 50)")
    ap.add_argument("--kalshi-slice-notional", type=float, default=5.0, help="USD per maker buy order slice on Kalshi (default 5)")
    ap.add_argument("--kalshi-max-notional", type=float, default=20.0, help="max USD position per market/game on Kalshi (default 20)")
    ap.add_argument("--min-spread", type=float, default=0.10, help="min clean ask - bid to quote/take (default 0.10)")
    ap.add_argument("--cancel-spread", type=float, default=0.05, help="cancel resting buys once spread <= this (default 0.05)")
    ap.add_argument("--close-spread", type=float, default=0.01, help="clean ask - bid <= this -> cancel sells & IOC close (default 0.01)")
    ap.add_argument("--depth-dk", type=float, default=0.15, help="discount below DraftKings fair for 2-way maker (default 0.15)")
    ap.add_argument("--front-max-dk", type=float, default=0.05, help="max chase closer to DraftKings fair (default 0.05)")
    ap.add_argument("--depth-default", type=float, default=0.22, help="discount below ESPN Predictor fair for 2-way maker (default 0.22)")
    ap.add_argument("--front-max-default", type=float, default=0.07, help="max chase closer to ESPN Predictor fair (default 0.07)")
    ap.add_argument("--depth-soccer", type=float, default=0.15, help="discount below DraftKings fair for soccer maker (default 0.15)")
    ap.add_argument("--front-max-soccer", type=float, default=0.05, help="max chase closer to fair for soccer (default 0.05)")
    ap.add_argument("--take-depth-dk", type=float, default=0.12, help="active TAKE discount with DraftKings odds (default 0.12)")
    ap.add_argument("--take-depth-pred", type=float, default=0.20, help="active TAKE discount with ESPN Predictor only (default 0.20)")
    ap.add_argument("--no-take", action="store_true", help="disable active IOC TAKE")
    ap.add_argument("--sell-markup-pred", type=float, default=0.05, help="passive TP sell markup above Predictor fair (default 0.05)")
    ap.add_argument("--sell-markup-dk", type=float, default=0.03, help="passive TP sell markup above DK fair (default 0.03)")
    ap.add_argument("--no-take-profit", action="store_true", help="disable passive Post-Only take-profit sell orders")
    ap.add_argument("--force-exit-hours", type=float, default=1.5, help="force-close window upper bound in hours (default 1.5)")
    ap.add_argument("--manual-window-hours", type=float, default=0.5, help="<= this many hours before kickoff is hands-off (default 0.5)")
    ap.add_argument("--min-open-hours", type=float, default=2.0, help="min hours before kickoff to open new buys (default 2.0)")
    ap.add_argument("--max-hours", type=float, default=504.0, help="max hours to event in scan (default 504 = 21 days)")
    ap.add_argument("--min-level-size", type=float, default=1.0, help="ignore dust levels below this size (default 1.0)")
    ap.add_argument("--min-outbid-notional", type=float, default=10.0, help="only chase if bids ahead total >= this USD (default 10)")
    ap.add_argument("--min-outbid-qty", type=float, default=5.0, help="only chase if bids ahead total >= this qty (default 5)")
    ap.add_argument("--min-exit-profit", type=float, default=0.01, help="min net profit/share after taker fee for 2%% close (default 0.01)")
    ap.add_argument("--min-price", type=float, default=0.02, help="min side buy price (default 0.02)")
    ap.add_argument("--max-price", type=float, default=0.95, help="max side buy price (default 0.95)")
    ap.add_argument("--ignore", nargs="*", default=[], help="market keys (tickers/slugs) to never touch")
    args = ap.parse_args()

    # Single-instance lock
    lock_path = "/tmp/sportalpha_bot.lock"
    lock_fd = open(lock_path, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"Another run_bot.py instance is already running ({lock_path})", file=sys.stderr)
        sys.exit(1)

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    cfg = StrategyConfig(
        min_spread=args.min_spread,
        cancel_spread=args.cancel_spread,
        close_spread=args.close_spread,
        force_exit_hours=args.force_exit_hours,
        manual_window_hours=args.manual_window_hours,
        min_open_hours=args.min_open_hours,
        slice_notional=args.slice_notional,
        max_market_notional=args.max_market_notional,
        depth_dk=args.depth_dk,
        front_max_dk=args.front_max_dk,
        depth_default=args.depth_default,
        front_max_default=args.front_max_default,
        depth_soccer=args.depth_soccer,
        front_max_soccer=args.front_max_soccer,
        take_depth_dk=args.take_depth_dk,
        take_depth_pred=args.take_depth_pred,
        enable_take=not args.no_take,
        enable_take_profit=not args.no_take_profit,
        sell_markup_pred=args.sell_markup_pred,
        sell_markup_dk=args.sell_markup_dk,
        min_price=args.min_price,
        max_price=args.max_price,
        min_level_size=args.min_level_size,
        min_outbid_notional=args.min_outbid_notional,
        min_outbid_qty=args.min_outbid_qty,
        min_exit_profit=args.min_exit_profit,
    )
    ignore = set(args.ignore or [])

    execs: dict = {}
    if args.venue in ("kalshi", "both"):
        execs["kalshi"] = KalshiExec()
    if args.venue in ("poly", "both"):
        execs["poly"] = PolyExec()

    espn = ESPNAnchor(
        schedule_ttl=float(args.scan_interval),
        summary_ttl=float(args.scan_interval),
        max_days_ahead=max(1, int(args.max_hours / 24.0) + 1),
    )

    cfgs: dict[str, StrategyConfig] = {
        "poly": cfg,
        "kalshi": replace(
            cfg,
            slice_notional=args.kalshi_slice_notional,
            max_market_notional=args.kalshi_max_notional,
        ),
    }

    mode = "DRY-RUN" if args.dry_run else "LIVE"
    _log(
        f"SportAlpha V2 starting [{mode}] venues={list(execs)} "
        f"fast={args.fast_interval}s quote={args.interval}s scan={args.scan_interval}s "
        f"poly=${cfgs['poly'].slice_notional:g}/${cfgs['poly'].max_market_notional:g} "
        f"kalshi=${cfgs['kalshi'].slice_notional:g}/${cfgs['kalshi'].max_market_notional:g} "
        f"depth(dk/pred/soc)={cfg.depth_dk:.2f}/{cfg.depth_default:.2f}/{cfg.depth_soccer:.2f} "
        f"close<={cfg.close_spread:.2f} tp={'ON' if cfg.enable_take_profit else 'OFF'}"
        f"(+{cfg.sell_markup_dk:.2f}/+{cfg.sell_markup_pred:.2f}) "
        f"take={'ON' if cfg.enable_take else 'OFF'}"
        f"({cfg.take_depth_dk:.2f}/{cfg.take_depth_pred:.2f})"
    )

    candidates: dict[str, dict[str, MarketMeta]] = {v: {} for v in execs}
    fairs: dict[str, dict[str, FairQuote]] = {v: {} for v in execs}
    kickoffs: dict[str, dict[str, datetime]] = {v: {} for v in execs}
    siblings_map: dict[str, dict[str, list[str]]] = {v: {} for v in execs}
    ioc_cooldown: dict[tuple[str, str], float] = {}
    step_up_ts: dict[tuple[str, str, str], float] = {}

    last_scan = 0.0
    last_quote = 0.0
    last_fast = 0.0

    while not _STOP:
        t_now = time.monotonic()

        # 1. Slow discovery + ESPN schedule/fair resolution (30m)
        if last_scan == 0.0 or (t_now - last_scan >= args.scan_interval):
            fresh_cands, fresh_fairs = _discover(execs, espn, args)
            for v in execs:
                if fresh_cands[v]:
                    candidates[v] = fresh_cands[v]
                    fairs[v] = fresh_fairs[v]
            last_scan = time.monotonic()

        t_now = time.monotonic()
        # 2. Full quote cycle (60s) vs 3. Fast EXIT/TAKE tick (10s)
        if args.once or last_quote == 0.0 or (t_now - last_quote >= args.interval):
            last_quote = t_now
            last_fast = t_now
            for v, ex in execs.items():
                if _STOP:
                    break
                try:
                    _run_venue_tick(
                        ex, candidates[v], fairs[v], kickoffs[v], siblings_map[v],
                        espn, cfgs[v], ignore, ioc_cooldown, step_up_ts,
                        dry_run=args.dry_run, fast_only=False,
                    )
                except Exception as e:  # noqa: BLE001
                    _log(f"{v} cycle FAILED: {e}")
        elif args.fast_interval > 0 and (t_now - last_fast >= args.fast_interval):
            last_fast = t_now
            for v, ex in execs.items():
                if _STOP:
                    break
                try:
                    _run_venue_tick(
                        ex, candidates[v], fairs[v], kickoffs[v], siblings_map[v],
                        espn, cfgs[v], ignore, ioc_cooldown, step_up_ts,
                        dry_run=args.dry_run, fast_only=True,
                    )
                except Exception as e:  # noqa: BLE001
                    _log(f"{v} fast-tick FAILED: {e}")

        if args.once or _STOP:
            break

        next_quote = last_quote + args.interval
        next_fast = (last_fast + args.fast_interval) if args.fast_interval > 0 else next_quote
        wait = max(1.0, min(next_quote, next_fast) - time.monotonic())
        _sleep_interruptible(wait)

    _log("SportAlpha V2 stopped cleanly.")
    lock_fd.close()


if __name__ == "__main__":
    main()
