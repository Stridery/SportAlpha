#!/usr/bin/env python3
"""Stateless 24/7 wide-spread trading bot (Kalshi + Polymarket US).

No SQLite, no local log files — every cycle reconciles directly against live
exchange balances, open orders, positions, and multi-level order books, and
writes concise single-line logs to stdout (captured by systemd / journald).

  python scripts/run_bot.py --dry-run --once      # safe single-cycle test
  python scripts/run_bot.py --dry-run             # paper-log loop
  python scripts/run_bot.py                       # live trading (default 5m/30m)
"""
from __future__ import annotations

import argparse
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
from sportalpha_arb.exec_types import MarketMeta, sibling_bounds  # noqa: E402
from sportalpha_arb.kalshi_exec import KalshiExec, kalshi_kickoff  # noqa: E402
from sportalpha_arb.poly_exec import PolyExec  # noqa: E402
from sportalpha_arb.strategy import Action, StrategyConfig, decide_market  # noqa: E402

_STOP = False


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
        time.sleep(min(1.0, max(0.0, end - time.monotonic())))


def _scan_args(args) -> SimpleNamespace:
    return SimpleNamespace(
        venue=args.venue,
        min_spread=args.min_spread,
        min_level_size=args.min_level_size,
        min_volume=args.min_volume,
        min_price=args.min_price,
        max_price=args.max_price,
        max_last_drop=args.max_last_drop,
        min_hours=args.min_open_hours,
        max_hours=args.max_hours,
        kalshi_categories=ws.KALSHI_CATS,
        poly_categories=ws.POLY_CATS,
        sports=ws.SPORTS,
        all_leagues=False,
        include_futures=False,
        kalshi_max_pages=300,
        poly_max_scan=200000,
        ws_timeout=60,
        no_dedup=True,
        out=None,
    )


def _discover(execs: dict, args) -> dict[str, dict[str, MarketMeta]]:
    """Run full venue scan and return {venue: {market_key: MarketMeta}}."""
    sargs = _scan_args(args)
    found: dict[str, dict[str, MarketMeta]] = {v: {} for v in execs}
    quiet = lambda *a: None  # noqa: E731

    if "kalshi" in execs:
        t0 = time.monotonic()
        try:
            krows = ws.kalshi_rows(sargs, quiet)
            for r in krows:
                found["kalshi"][r.key] = MarketMeta(
                    "kalshi", r.key, r.league, r.game,
                    kalshi_kickoff(r.event_time), r.last, r.volume_total or 0.0,
                    siblings=list(r.siblings),
                )
            _log(f"scan kalshi: {len(krows)} candidates in {time.monotonic() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            _log(f"scan kalshi FAILED: {e}")

    if "poly" in execs:
        t0 = time.monotonic()
        try:
            prows = ws.poly_rows(execs["poly"].cli, sargs, quiet)
            for r in prows:
                found["poly"][r.key] = MarketMeta(
                    "poly", r.key, r.league, r.game,
                    r.event_time, r.last, r.volume_total or 0.0,
                    siblings=list(r.siblings),
                )
            _log(f"scan poly: {len(prows)} candidates in {time.monotonic() - t0:.1f}s")
        except Exception as e:  # noqa: BLE001
            _log(f"scan poly FAILED: {e}")

    return found


def _is_sports_position(venue: str, key: str) -> bool:
    """Guardrail so stateless restarts never touch non-sports manual positions."""
    if venue == "poly":
        parts = key.split("-")
        code = parts[1] if len(parts) > 1 else ""
        return code in ws._POLY_LEAGUE or ("f1" in parts[:2])
    # Kalshi sports game tickers start with KX and end with team/outcome suffix
    return key.upper().startswith("KX") and "ADVANCE" not in key.upper()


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
    return False


def _run_venue_tick(
    ex,
    candidates: dict[str, MarketMeta],
    kickoffs: dict[str, datetime],
    siblings_map: dict[str, list[str]],
    cfg: StrategyConfig,
    ignore: set[str],
    dry_run: bool,
) -> None:
    now = datetime.now(timezone.utc)
    buying_power = ex.get_buying_power()
    open_orders = ex.get_open_orders()
    positions = ex.get_positions(open_orders)

    orders_by_key: dict[str, list] = {}
    for o in open_orders:
        orders_by_key.setdefault(o.market_key, []).append(o)

    # Both YES (> 0) and NO (< 0) positions are managed (manual live bets inside
    # manual_window_hours are skipped automatically in decide_market).
    managed_pos = {k: p for k, p in positions.items()
                   if k not in ignore and (k in candidates or _is_sports_position(ex.venue, k))}
    bot_order_keys = {o.market_key for o in open_orders if o.is_bot and o.market_key not in ignore}
    cand_keys = {k for k in candidates if k not in ignore}
    tracked = sorted(set(managed_pos) | bot_order_keys | cand_keys)

    _log(f"{ex.venue} tick: bp=${buying_power:.2f} pos={len(managed_pos)} "
         f"open_orders={len(open_orders)} candidates={len(cand_keys)}")

    if not tracked:
        return

    cached_last = {k: m.last for k, m in candidates.items()}
    for k, m in candidates.items():
        if m.kickoff is not None:
            kickoffs[k] = m.kickoff
        if m.siblings:
            siblings_map[k] = m.siblings

    missing_ko = [k for k in tracked if k not in kickoffs]
    if missing_ko:
        kickoffs.update(ex.get_kickoffs(missing_ko))

    # Fetch books for tracked markets AND their mutually exclusive game siblings
    book_keys = list(dict.fromkeys(
        tracked + [s for k in tracked for s in siblings_map.get(k, [])]
    ))
    books = ex.get_books(book_keys, cached_last)

    # Process order: 1) positions (free cash first), 2) open orders, 3) new candidates (soonest kickoff first)
    def sort_key(k: str):
        has_pos = 0 if k in managed_pos else 1
        has_ord = 0 if k in bot_order_keys else 1
        ko = kickoffs.get(k)
        h = (ko - now).total_seconds() / 3600.0 if ko else 1e9
        vol = candidates[k].volume_total if k in candidates else 0.0
        return (has_pos, has_ord, h, -vol)

    n_actions = 0
    for key in sorted(tracked, key=sort_key):
        if _STOP:
            break
        book = books.get(key)
        if book is None:
            continue
        ko = kickoffs.get(key)
        hours = (ko - now).total_seconds() / 3600.0 if ko else None

        sib_keys = siblings_map.get(key, [])
        sib_qs = []
        for sk in sib_keys:
            sb = books.get(sk)
            if sb is not None:
                sib_qs.append((sb.best_bid(cfg.min_level_size)[0], sb.best_ask(cfg.min_level_size)[0]))
        syn_bid, syn_ask = sibling_bounds(sib_qs, complete=(len(sib_qs) == len(sib_keys) and len(sib_keys) > 0))

        actions = decide_market(
            market_key=key,
            hours_to_kickoff=hours,
            book=book,
            pos=managed_pos.get(key),
            open_orders=orders_by_key.get(key, []),
            buying_power=buying_power,
            cfg=cfg,
            is_candidate=(key in cand_keys),
            reserves_cash=ex.reserves_cash,
            syn_bid=syn_bid,
            syn_ask=syn_ask,
        )
        for act in actions:
            try:
                did = _execute_action(ex, act, dry_run)
                if did:
                    n_actions += 1
                    if ex.reserves_cash and act.price and act.qty:
                        if act.kind == "place_buy_yes":
                            buying_power = max(0.0, buying_power - act.price * act.qty)
                        elif act.kind == "place_buy_no":
                            buying_power = max(0.0, buying_power - (1.0 - act.price) * act.qty)
            except Exception as e:  # noqa: BLE001
                _log(f"{ex.venue} ERROR {act.kind} {key}: {e}")

    _log(f"{ex.venue} tick done: {n_actions} action(s)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venue", choices=["kalshi", "poly", "both"], default="both")
    ap.add_argument("--dry-run", action="store_true", help="log intended actions without placing/canceling orders")
    ap.add_argument("--once", action="store_true", help="run a single cycle and exit")
    ap.add_argument("--interval", type=int, default=300, help="fast management loop seconds (default 300 = 5m)")
    ap.add_argument("--scan-interval", type=int, default=1800, help="full discovery scan seconds (default 1800 = 30m)")
    ap.add_argument("--slice-notional", type=float, default=10.0, help="USD per buy order slice (default 10)")
    ap.add_argument("--max-market-notional", type=float, default=30.0, help="max USD position per market (default 30)")
    ap.add_argument("--min-spread", type=float, default=0.15, help="min ask - bid to quote/chase (default 0.15)")
    ap.add_argument("--close-spread", type=float, default=0.05, help="ask - bid <= this -> IOC sell close (default 0.05)")
    ap.add_argument("--force-exit-hours", type=float, default=1.5, help="force-close window upper bound in hours before kickoff (default 1.5)")
    ap.add_argument("--manual-window-hours", type=float, default=0.5, help="<= this many hours before kickoff (incl. live) is hands-off manual zone (default 0.5)")
    ap.add_argument("--min-open-hours", type=float, default=2.0, help="min hours before kickoff to open new buys (default 2.0)")
    ap.add_argument("--max-hours", type=float, default=720.0, help="max hours to event in scan (default 720)")
    ap.add_argument("--min-level-size", type=float, default=1.0, help="ignore dust levels below this size (default 1.0)")
    ap.add_argument("--min-outbid-notional", type=float, default=10.0, help="only reprice if bids above us total >= this USD (default 10)")
    ap.add_argument("--min-last-discount", type=float, default=0.06, help="buy price must be at least this far below last trade (default 0.06)")
    ap.add_argument("--min-volume", type=float, default=0.0, help="min total traded volume in scan (default 0)")
    ap.add_argument("--min-price", type=float, default=0.10, help="min bid / last price (default 0.10)")
    ap.add_argument("--max-price", type=float, default=0.90, help="max last price (default 0.90)")
    ap.add_argument("--max-last-drop", type=float, default=0.15, help="max last - ask drop allowed in scan (default 0.15)")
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
        close_spread=args.close_spread,
        force_exit_hours=args.force_exit_hours,
        manual_window_hours=args.manual_window_hours,
        min_open_hours=args.min_open_hours,
        slice_notional=args.slice_notional,
        max_market_notional=args.max_market_notional,
        min_price=args.min_price,
        max_price=args.max_price,
        min_level_size=args.min_level_size,
        min_outbid_notional=args.min_outbid_notional,
        min_last_discount=args.min_last_discount,
    )
    ignore = set(args.ignore or [])

    execs: dict = {}
    if args.venue in ("kalshi", "both"):
        execs["kalshi"] = KalshiExec()
    if args.venue in ("poly", "both"):
        execs["poly"] = PolyExec()

    mode = "DRY-RUN" if args.dry_run else "LIVE"
    _log(f"SportAlpha bot starting [{mode}] venues={list(execs)} interval={args.interval}s "
         f"scan={args.scan_interval}s slice=${cfg.slice_notional:g} cap=${cfg.max_market_notional:g} "
         f"spread>={cfg.min_spread:.2f} close<={cfg.close_spread:.2f} "
         f"exit=({cfg.manual_window_hours:g}h..{cfg.force_exit_hours:g}h] open>{cfg.min_open_hours:g}h")

    candidates: dict[str, dict[str, MarketMeta]] = {v: {} for v in execs}
    kickoffs: dict[str, dict[str, datetime]] = {v: {} for v in execs}
    siblings_map: dict[str, dict[str, list[str]]] = {v: {} for v in execs}
    last_scan = 0.0

    while not _STOP:
        t_round = time.monotonic()
        if t_round - last_scan >= args.scan_interval or last_scan == 0.0:
            fresh = _discover(execs, args)
            for v, fmap in fresh.items():
                if fmap:
                    candidates[v] = fmap
            last_scan = time.monotonic()

        for v, ex in execs.items():
            if _STOP:
                break
            try:
                _run_venue_tick(ex, candidates[v], kickoffs[v], siblings_map[v], cfg, ignore, args.dry_run)
            except Exception as e:  # noqa: BLE001
                _log(f"{v} tick FAILED: {e}")

        if args.once or _STOP:
            break
        wait = max(5.0, args.interval - (time.monotonic() - t_round))
        _sleep_interruptible(wait)

    _log("SportAlpha bot stopped cleanly.")
    lock_fd.close()


if __name__ == "__main__":
    main()
