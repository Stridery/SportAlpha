"""Stateless V2 ESPN-anchored wide-spread decision engine (Kalshi + Polymarket US).

Pure functions only (no I/O, no disk persistence). Every tick reconciles directly
against live exchange balances, open orders, positions, multi-level books, and
in-memory ESPN fair probabilities.

Core rules:
  - Strict ESPN anchor: only quote/take markets with a valid, non-glitching ESPN fair.
  - Maker quoting: YES & NO anchored at (fair - depth), stepping ahead up to front_max
    when competing bids ahead total >= min_outbid_notional & >= min_outbid_qty; holds
    FIFO priority at same price and waits pullback_cooldown_sec before stepping down.
    (On Kalshi 2-way split games, passive Maker quotes YES only per ticker to avoid
    locking double cash across equivalent TeamA-NO / TeamB-YES markets.)
  - Active TAKE: IOC buy on YES or NO whenever resting offers sit >= take_depth below
    ESPN fair in a verified thin book (passing MM-wall and sibling_bounds checks; caller
    performs live single-game ESPN refresh before firing IOC).
  - Exits: NO passive resting sell orders; hold until spread converges <= close_spread
    (default 2c, profitable net of taker fee) or pre-kickoff force-exit window
    (0.5h .. 1.5h], then sweep bids/offers with IOC to close cleanly in one shot.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .espn_anchor import FairQuote
from .exec_types import Book, OpenOrder, Position, taker_fee


@dataclass
class StrategyConfig:
    min_spread: float = 0.10            # required clean ask - bid to quote / take
    cancel_spread: float = 0.05         # cancel resting entry buys once spread <= 5c
    close_spread: float = 0.01          # clean ask - bid <= 1c (fully converged, profitable) -> IOC close
    force_exit_hours: float = 1.5       # (manual_window_hours, 1.5h] -> cancel buys/sells & force close
    manual_window_hours: float = 0.5    # <= 0.5h before kickoff (or live) -> hands-off
    min_open_hours: float = 2.0         # only open brand-new buys / takes > 2h before kickoff
    slice_notional: float = 20.0        # USD per maker buy order slice
    max_market_notional: float = 50.0   # max USD position cost per market / game
    depth_dk: float = 0.15              # DraftKings-anchored 2-way: base bid = fair - 15c
    front_max_dk: float = 0.05          # DraftKings-anchored 2-way: chase up to fair - 10c
    depth_default: float = 0.22         # ESPN Predictor-only (early college): base bid = fair - 22c
    front_max_default: float = 0.07     # ESPN Predictor-only: chase up to fair - 15c
    depth_soccer: float = 0.15          # Soccer 1X2 (DK-anchored): base bid = fair - 15c
    front_max_soccer: float = 0.05      # Soccer 1X2 (DK-anchored): chase up to fair - 10c
    take_depth_dk: float = 0.12         # active TAKE discount with DraftKings odds
    take_depth_pred: float = 0.20       # active TAKE discount with ESPN Predictor only
    enable_take: bool = True            # enable active IOC TAKE
    enable_take_profit: bool = True     # rest passive Post-Only sell orders above ESPN fair
    sell_markup_pred: float = 0.05      # passive sell >= fair + 5c for ESPN Predictor
    sell_markup_dk: float = 0.03        # passive sell >= fair + 3c for DraftKings
    min_tp_profit_pred: float = 0.12    # passive sell >= avg_price + 12c for Predictor
    min_tp_profit_dk: float = 0.10      # passive sell >= avg_price + 10c for DK
    sell_reprice_tol: float = 0.03      # only amend resting sell if price shifts >= 3c
    min_price: float = 0.02             # floor for side buy price (YES px or NO px)
    max_price: float = 0.95             # ceiling for side buy price
    min_level_size: float = 1.0         # ignore fractional dust levels < 1 share
    min_outbid_notional: float = 10.0   # only chase if competing bids ahead total >= $10
    min_outbid_qty: float = 5.0         # ... and at least 5 contracts
    min_exit_profit: float = 0.01       # min net profit/share (after taker fee) for tight-spread close
    exit_sweep_slip: float = 0.05       # max slippage below best bid in force-exit sweep
    pullback_cooldown_sec: float = 900.0  # hold stepped-up price for 15m before stepping down


@dataclass
class Action:
    kind: str                           # "place_buy_yes" | "place_buy_no" | "modify_buy" |
                                        # "place_sell_yes" | "place_sell_no" | "modify_sell" | "cancel" |
                                        # "sell_yes_ioc" | "sell_no_ioc" | "take_yes_ioc" | "take_no_ioc" | "warn"
    market_key: str
    reason: str
    price: float | None = None          # always YES-anchored (for NO orders, NO price = 1 - price)
    qty: float | None = None
    order: OpenOrder | None = None
    step_up_side: str | None = None     # "yes" | "no" when a buy stepped above base (caller records ts)


@dataclass
class TakePlan:
    side: str                           # "yes" | "no"
    yes_price: float                    # YES-anchored IOC limit price
    side_price: float                   # effective price for the side bought (YES px or NO px)
    qty: float                          # integer contracts to request
    expected_gain: float                # estimated USD edge sum(q * (fair - p))
    fair_side: float                    # ESPN fair probability for this side
    source: str                         # "dk" | "pred"
    summary: str                        # human-readable top cheap levels


def _pos_cost(pos: Position | None, book: Book) -> float:
    if pos is None or abs(pos.qty) < 1e-6:
        return 0.0
    if pos.cost is not None and pos.cost > 0:
        return pos.cost
    if pos.avg_price is not None and pos.avg_price > 0:
        return abs(pos.qty) * pos.avg_price
    ref = (book.last if pos.qty > 0 else (1.0 - book.last)) if book.last is not None else 0.50
    return abs(pos.qty) * ref


def _floor_cent(px: float) -> float:
    return round(math.floor(px / 0.01 + 1e-9) * 0.01, 2)


def _ceil_cent(px: float) -> float:
    return round(math.ceil(px / 0.01 - 1e-9) * 0.01, 2)


def decide_exit(
    market_key: str,
    hours_to_kickoff: float | None,
    book: Book,
    pos: Position | None,
    open_orders: list[OpenOrder],
    cfg: StrategyConfig,
    in_ioc_cooldown: bool = False,
) -> tuple[list[Action], bool]:
    """Evaluate position exit rules only (used by both 10s Fast Tick and 60s Quote Cycle).

    Returns (actions, handled): when handled is True, caller should skip quoting/taking
    for this market on this tick (manual window, force-exit window, or spread-closed exit).
    """
    actions: list[Action] = []

    # 0. Unknown kickoff -> fail-safe hands-off on everything
    if hours_to_kickoff is None:
        return actions, True

    bot_buys = [o for o in open_orders if o.side in ("buy_yes", "buy_no") and o.is_bot]

    # 0b. Manual live-bet window (<= 0.5h): NEVER touch positions or manual orders,
    #     but still cancel any lingering bot resting buy orders so they never fill live!
    if hours_to_kickoff <= cfg.manual_window_hours:
        for o in bot_buys:
            actions.append(Action("cancel", market_key, "manual_window_cancel_bot_buy", order=o))
        return actions, True

    clean_bk = book.without_orders(open_orders)
    min_sz = cfg.min_level_size
    bid, bsz = clean_bk.best_bid(min_sz)
    ask, asz = clean_bk.best_ask(min_sz)

    bot_sells = [o for o in open_orders if o.side in ("sell_yes", "sell_no") and o.is_bot]
    bot_sell_yes_qty = sum(o.remaining_qty for o in bot_sells if o.side == "sell_yes")
    bot_sell_no_qty = sum(o.remaining_qty for o in bot_sells if o.side == "sell_no")
    has_yes = pos is not None and pos.qty > 1e-6
    has_no = pos is not None and pos.qty < -1e-6
    yes_close_qty = min(pos.qty, pos.available_qty + bot_sell_yes_qty) if has_yes else 0.0
    no_close_qty = min(abs(pos.qty), pos.available_qty + bot_sell_no_qty) if has_no else 0.0

    # 1. Force-exit window (0.5h .. 1.5h]: cancel bot buys & resting sells, then sweep with IOC
    in_force_exit = (
        hours_to_kickoff is not None
        and cfg.manual_window_hours < hours_to_kickoff <= cfg.force_exit_hours
    )
    if in_force_exit:
        for o in bot_buys + bot_sells:
            actions.append(Action("cancel", market_key, "force_exit_window", order=o))
        if not in_ioc_cooldown:
            if has_yes and yes_close_qty > 1e-6:
                if bid is not None:
                    floor = max(0.01, round(bid - cfg.exit_sweep_slip, 2))
                    lim, avail = clean_bk.sweep_sell_yes(yes_close_qty, floor)
                    if lim is not None and avail >= 0.01:
                        actions.append(Action(
                            "sell_yes_ioc", market_key,
                            f"force_exit_pre_kickoff(bid={bid:.2f},lim={lim:.2f})",
                            price=lim, qty=avail,
                        ))
                else:
                    actions.append(Action("warn", market_key, "force_exit_pre_kickoff:no_bid",
                                          qty=yes_close_qty))
            elif has_no and no_close_qty > 1e-6:
                if ask is not None:
                    ceil = min(0.99, round(ask + cfg.exit_sweep_slip, 2))
                    lim, avail = clean_bk.sweep_sell_no(no_close_qty, ceil)
                    if lim is not None and avail >= 0.01:
                        actions.append(Action(
                            "sell_no_ioc", market_key,
                            f"force_exit_pre_kickoff(ask={ask:.2f},lim={lim:.2f})",
                            price=lim, qty=avail,
                        ))
                else:
                    actions.append(Action("warn", market_key, "force_exit_pre_kickoff:no_ask",
                                          qty=no_close_qty))
        return actions, True

    # 2. Spread-converged exit (clean spread <= close_spread, default 1c, profitable net of taker fee)
    if (has_yes or has_no) and not in_ioc_cooldown:
        tight_book = (
            bid is not None and ask is not None
            and (ask - bid) <= cfg.close_spread + 1e-9
            and (bsz or 0.0) >= min_sz and (asz or 0.0) >= min_sz
        )
        if tight_book and bid is not None and ask is not None:
            spd = ask - bid
            sweep_tol = max(cfg.close_spread, 0.02)
            if has_yes and yes_close_qty > 1e-6:
                min_px = (
                    (pos.avg_price + taker_fee(bid) + cfg.min_exit_profit)
                    if pos.avg_price is not None else 0.01
                )
                if bid >= min_px - 1e-9:
                    floor = max(min_px, round(bid - sweep_tol, 4))
                    lim, avail = clean_bk.sweep_sell_yes(yes_close_qty, floor)
                    if lim is not None and avail >= 0.01:
                        reason = f"spread_closed({spd:.2f},avg={pos.avg_price or 0:.2f},lim={lim:.2f})"
                        for o in bot_buys + bot_sells:
                            actions.append(Action("cancel", market_key, f"exit:{reason}", order=o))
                        actions.append(Action("sell_yes_ioc", market_key, reason, price=lim, qty=avail))
                        return actions, True
            elif has_no and no_close_qty > 1e-6:
                no_bid = round(1.0 - ask, 4)
                min_no_px = (
                    (pos.avg_price + taker_fee(no_bid) + cfg.min_exit_profit)
                    if pos.avg_price is not None else 0.01
                )
                if no_bid >= min_no_px - 1e-9:
                    max_yes_ask = min(round(1.0 - min_no_px, 4), round(ask + sweep_tol, 4))
                    lim, avail = clean_bk.sweep_sell_no(no_close_qty, max_yes_ask)
                    if lim is not None and avail >= 0.01:
                        reason = f"spread_closed({spd:.2f},no_avg={pos.avg_price or 0:.2f},no_lim={1 - lim:.2f})"
                        for o in bot_buys + bot_sells:
                            actions.append(Action("cancel", market_key, f"exit:{reason}", order=o))
                        actions.append(Action("sell_no_ioc", market_key, reason, price=lim, qty=avail))
                        return actions, True

    return actions, False


def decide_take(
    market_key: str,
    hours_to_kickoff: float | None,
    book: Book,
    pos: Position | None,
    open_orders: list[OpenOrder],
    buying_power: float,
    fair: FairQuote | None,
    cfg: StrategyConfig,
    syn_bid: float | None = None,
    syn_ask: float | None = None,
    game_pos_usd: float | None = None,
    in_ioc_cooldown: bool = False,
) -> TakePlan | None:
    """Evaluate active IOC TAKE on YES or NO side.

    Returns the best TakePlan (highest expected USD gain) or None.
    Caller must run a live single-game ESPN refresh (`espn.refresh_live`) and re-call
    `decide_take` before sending the real IOC order!
    """
    if not cfg.enable_take or in_ioc_cooldown or fair is None or fair.jump_blocked:
        return None
    if hours_to_kickoff is None or hours_to_kickoff <= cfg.min_open_hours:
        return None

    clean_bk = book.without_orders(open_orders)
    has_yes = pos is not None and pos.qty > 1e-6
    has_no = pos is not None and pos.qty < -1e-6

    used_usd = game_pos_usd if game_pos_usd is not None else _pos_cost(pos, clean_bk)
    rem_cap = cfg.max_market_notional - used_usd
    budget = min(rem_cap, max(0.0, buying_power - 0.05))
    if budget < 1.0:
        return None

    td = cfg.take_depth_dk if fair.source == "dk" else cfg.take_depth_pred
    best_plan: TakePlan | None = None

    for side in ("yes", "no"):
        if side == "yes" and has_no:
            continue
        if side == "no" and has_yes:
            continue

        f = fair.prob_yes if side == "yes" else (1.0 - fair.prob_yes)
        max_side_px = f - td
        if max_side_px < cfg.min_price:
            continue

        if side == "yes":
            cheap = clean_bk.cheap_yes_offers(max_side_px)
            if not cheap:
                continue
            # 1. Thin book without the cheap offers
            rest = min((px for px, _ in clean_bk.offers if px > max_side_px + 1e-9), default=1.0)
            bb = max((px for px, _ in clean_bk.bids), default=0.0)
            if rest - bb < cfg.min_spread - 1e-9:
                continue
            # 2. MM multi-level wall guard (sizable bid + >=3 sizable cheap ask levels within 5c)
            sbid = clean_bk.sizable_bid(10.0)
            if (
                sbid is not None
                and cheap[0][0] - sbid <= 0.05 + 1e-9
                and sum(1 for _, q in cheap if q >= 5.0) >= 3
            ):
                continue
            # 3. Sibling no-arbitrage cross-check: if siblings already imply low fair, skip!
            if syn_ask is not None and syn_ask <= max_side_px + 0.05:
                continue
        else:
            cheap = clean_bk.cheap_no_offers(max_side_px)
            if not cheap:
                continue
            # NO offers come from YES bids (no_px = 1 - yes_bid)
            rest = min(
                (round(1.0 - px, 4) for px, _ in clean_bk.bids if (1.0 - px) > max_side_px + 1e-9),
                default=1.0,
            )
            bb_no = max((round(1.0 - px, 4) for px, _ in clean_bk.offers), default=0.0)
            if rest - bb_no < cfg.min_spread - 1e-9:
                continue
            sask_yes = clean_bk.sizable_ask(10.0)
            sbid_no = round(1.0 - sask_yes, 4) if sask_yes is not None else None
            if (
                sbid_no is not None
                and cheap[0][0] - sbid_no <= 0.05 + 1e-9
                and sum(1 for _, q in cheap if q >= 5.0) >= 3
            ):
                continue
            if syn_bid is not None and (1.0 - syn_bid) <= max_side_px + 0.05:
                continue

        # Size integer shares across cheap levels, reserving taker fee + 0.2c pad
        left = budget
        qty = 0.0
        lim_side: float | None = None
        for p, q in cheap:
            if p < 0.01 or p > 0.99:
                continue
            eff_p = p + taker_fee(p) + 0.002
            k = min(q, math.floor(left / eff_p))
            if k < 1:
                break
            qty += k
            left -= k * eff_p
            lim_side = p
        if lim_side is None or qty < 1:
            continue

        # Exchange margin check prices full IOC qty at worst limit price + taker fee
        max_qty = math.floor(max(0.0, buying_power - 0.05) / (lim_side + taker_fee(lim_side) + 0.002))
        qty = float(min(int(qty), int(max_qty)))
        if qty < 1:
            continue

        yes_px = round(lim_side, 2) if side == "yes" else round(1.0 - lim_side, 2)
        if not (0.01 <= yes_px <= 0.99):
            continue

        exp_gain = sum(min(q, qty) * (f - p) for p, q in cheap[:4])
        summary = " ".join(f"{q:.0f}@{p:.2f}" for p, q in cheap[:3])
        plan = TakePlan(
            side=side,
            yes_price=yes_px,
            side_price=round(lim_side, 2),
            qty=qty,
            expected_gain=exp_gain,
            fair_side=f,
            source=fair.source,
            summary=summary,
        )
        if best_plan is None or plan.expected_gain > best_plan.expected_gain:
            best_plan = plan

    return best_plan


def decide_market(
    market_key: str,
    hours_to_kickoff: float | None,
    book: Book,
    pos: Position | None,
    open_orders: list[OpenOrder],
    buying_power: float,
    cfg: StrategyConfig,
    is_candidate: bool,
    fair: FairQuote | None = None,
    is_soccer: bool = False,
    is_two_way_split: bool = False,
    reserves_cash: bool = False,
    syn_bid: float | None = None,
    syn_ask: float | None = None,
    game_pos_usd: float | None = None,
    now_ts: float = 0.0,
    yes_step_up_ts: float = 0.0,
    no_step_up_ts: float = 0.0,
    in_ioc_cooldown: bool = False,
) -> list[Action]:
    """Return ordered list of Maker + Exit actions for a single market on a 60s Quote Cycle."""
    # 0-2. Manual window / Force-exit / 2% Spread-converged exit
    exit_actions, handled = decide_exit(
        market_key=market_key,
        hours_to_kickoff=hours_to_kickoff,
        book=book,
        pos=pos,
        open_orders=open_orders,
        cfg=cfg,
        in_ioc_cooldown=in_ioc_cooldown,
    )
    if handled:
        return exit_actions

    actions: list[Action] = list(exit_actions)
    clean_bk = book.without_orders(open_orders)
    min_sz = cfg.min_level_size
    bid, _ = clean_bk.best_bid(min_sz)
    ask, _ = clean_bk.best_ask(min_sz)
    eff_bid = 0.01 if bid is None else bid
    eff_ask = 0.99 if ask is None else ask

    # Sibling-constrained effective bounds for entry/chase
    yes_eff_ask = min(eff_ask, syn_ask) if syn_ask is not None else eff_ask
    no_eff_bid_base = max(eff_bid, syn_bid) if syn_bid is not None else eff_bid
    yes_spread = yes_eff_ask - eff_bid
    no_spread = eff_ask - no_eff_bid_base

    bot_buy_yes = [o for o in open_orders if o.side == "buy_yes" and o.is_bot]
    bot_buy_no = [o for o in open_orders if o.side == "buy_no" and o.is_bot]
    bot_sell_yes = [o for o in open_orders if o.side == "sell_yes" and o.is_bot]
    bot_sell_no = [o for o in open_orders if o.side == "sell_no" and o.is_bot]
    manual_buy_yes = [o for o in open_orders if o.side == "buy_yes" and not o.is_bot]
    manual_buy_no = [o for o in open_orders if o.side == "buy_no" and not o.is_bot]
    manual_sell_yes_qty = sum(o.remaining_qty for o in open_orders if o.side == "sell_yes" and not o.is_bot)
    manual_sell_no_qty = sum(o.remaining_qty for o in open_orders if o.side == "sell_no" and not o.is_bot)

    has_yes = pos is not None and pos.qty > 1e-6
    has_no = pos is not None and pos.qty < -1e-6

    # Clean up orphan passive sell orders when flat on that side
    if not has_yes and bot_sell_yes:
        for o in bot_sell_yes:
            actions.append(Action("cancel", market_key, "orphan_sell_yes", order=o))
        bot_sell_yes = []
    if not has_no and bot_sell_no:
        for o in bot_sell_no:
            actions.append(Action("cancel", market_key, "orphan_sell_no", order=o))
        bot_sell_no = []

    # Strict ESPN Anchor check: no valid fair -> cancel bot entries and stop
    if fair is None or fair.jump_blocked:
        reason = "espn_jump_blocked" if (fair and fair.jump_blocked) else "no_espn_anchor"
        for o in bot_buy_yes + bot_buy_no:
            actions.append(Action("cancel", market_key, reason, order=o))
        return actions

    # Never keep open buy orders on the OPPOSITE side of an existing position
    allow_yes = not has_no
    allow_no = (not has_yes) and (not is_two_way_split)
    if not allow_yes:
        for o in bot_buy_yes:
            actions.append(Action("cancel", market_key, "holding_no_cancel_yes", order=o))
        bot_buy_yes = []
    if not allow_no:
        reason = "kalshi_2way_yes_only" if is_two_way_split else "holding_yes_cancel_no"
        for o in bot_buy_no:
            actions.append(Action("cancel", market_key, reason, order=o))
        bot_buy_no = []

    if is_soccer:
        depth, front = cfg.depth_soccer, cfg.front_max_soccer
    elif fair.source == "dk":
        depth, front = cfg.depth_dk, cfg.front_max_dk
    else:
        depth, front = cfg.depth_default, cfg.front_max_default
    pos_usd = game_pos_usd if game_pos_usd is not None else _pos_cost(pos, clean_bk)
    avail_bp = buying_power
    my_yes_px: float | None = None

    # ------------------------------------------------- 3. YES side (ESPN-anchored)
    if allow_yes:
        f_yes = fair.prob_yes
        base_yes = _floor_cent(f_yes - depth)
        cap_yes = min(cfg.max_price, _floor_cent(f_yes - depth + front))

        def _yes_valid(px: float) -> bool:
            if px < cfg.min_price - 1e-9 or px > cap_yes + 1e-9 or px > cfg.max_price + 1e-9:
                return False
            if yes_eff_ask - px < cfg.min_spread - 1e-9:
                return False
            if ask is not None and px >= ask - 1e-9:
                return False
            return True

        if bot_buy_yes:
            ordered = sorted(bot_buy_yes, key=lambda o: -o.price)
            primary = ordered[0]
            for extra in ordered[1:]:
                actions.append(Action("cancel", market_key, "duplicate_buy_yes", order=extra))

            if yes_spread <= cfg.cancel_spread + 1e-9:
                actions.append(Action("cancel", market_key, f"spread_narrowed({yes_spread:.2f})", order=primary))
            elif pos_usd >= cfg.max_market_notional - 1e-6:
                actions.append(Action("cancel", market_key, "max_position_reached", order=primary))
            elif cap_yes < cfg.min_price - 1e-9:
                actions.append(Action("cancel", market_key, f"yes_below_min(fair={f_yes:.2f})", order=primary))
            else:
                comp_bid = clean_bk.best_bid(min_sz)[0]
                cur_px = round(primary.price, 2)
                desired = cur_px
                step_up = False

                if cur_px < base_yes - 1e-9 or cur_px > cap_yes + 1e-9 or not _yes_valid(cur_px):
                    # Fair moved or order out of bounds -> recompute fresh target
                    desired = base_yes
                    if comp_bid is not None and comp_bid >= base_yes - 1e-9:
                        above_usd = clean_bk.notional_above(base_yes - 0.005)
                        above_qty = clean_bk.qty_above(base_yes - 0.005)
                        if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                            desired = min(round(comp_bid + 0.01, 2), cap_yes)
                            step_up = desired > base_yes + 1e-9
                elif comp_bid is not None and comp_bid > cur_px + 1e-9:
                    # Competitor strictly ahead of us
                    above_usd = clean_bk.notional_above(cur_px)
                    above_qty = clean_bk.qty_above(cur_px)
                    if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                        desired = min(round(comp_bid + 0.01, 2), cap_yes)
                        step_up = desired > base_yes + 1e-9
                elif comp_bid is not None and abs(comp_bid - cur_px) <= 1e-9:
                    # Joined at same price behind us -> hold FIFO priority!
                    desired = cur_px
                else:
                    # Nobody at/ahead -> consider stepping back toward base after cooldown
                    ideal = base_yes
                    if comp_bid is not None and comp_bid >= base_yes - 1e-9:
                        above_usd = clean_bk.notional_above(base_yes - 0.005)
                        above_qty = clean_bk.qty_above(base_yes - 0.005)
                        if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                            ideal = min(round(comp_bid + 0.01, 2), cap_yes)
                    if ideal < cur_px - 1e-9 and (now_ts - yes_step_up_ts) < cfg.pullback_cooldown_sec:
                        desired = cur_px
                    else:
                        desired = ideal

                if not _yes_valid(desired):
                    actions.append(Action(
                        "cancel", market_key,
                        f"yes_invalid(px={desired:.2f},fair={f_yes:.2f},ask={yes_eff_ask:.2f})",
                        order=primary,
                    ))
                else:
                    new_qty = primary.remaining_qty
                    need_shrink = (not reserves_cash) and (new_qty * desired > avail_bp + 1e-6)
                    if need_shrink:
                        new_qty = float(int(max(0.0, avail_bp - 0.05) / desired))
                    if new_qty < 1.0 - 1e-9 and need_shrink:
                        actions.append(Action("cancel", market_key, "insufficient_buying_power", order=primary))
                    elif abs(desired - cur_px) >= 0.01 - 1e-9 or need_shrink:
                        actions.append(Action(
                            "modify_buy", market_key,
                            f"reprice_yes({cur_px:.2f}->{desired:.2f},fair={f_yes:.2f}[{fair.source}])",
                            price=desired, qty=new_qty, order=primary,
                            step_up_side=("yes" if step_up else None),
                        ))
                        my_yes_px = desired
                    else:
                        my_yes_px = cur_px

        elif (
            (is_candidate or has_yes)
            and not manual_buy_yes
            and hours_to_kickoff is not None and hours_to_kickoff > cfg.min_open_hours
            and yes_spread >= cfg.min_spread - 1e-9
            and cap_yes >= cfg.min_price - 1e-9
        ):
            rem_cap = cfg.max_market_notional - pos_usd
            budget = min(cfg.slice_notional, rem_cap, max(0.0, avail_bp - 0.05))
            if rem_cap >= 1.0 and budget >= 2.0:
                target = base_yes
                step_up = False
                if bid is not None and bid >= base_yes - 1e-9:
                    above_usd = clean_bk.notional_above(base_yes - 0.005)
                    above_qty = clean_bk.qty_above(base_yes - 0.005)
                    if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                        target = min(round(bid + 0.01, 2), cap_yes)
                        step_up = target > base_yes + 1e-9
                if _yes_valid(target):
                    qty = int(budget / target)
                    if qty >= 1:
                        actions.append(Action(
                            "place_buy_yes", market_key,
                            f"new_yes(fair={f_yes:.2f}[{fair.source}],disc={f_yes - target:.2f},spd={yes_eff_ask - target:.2f})",
                            price=target, qty=float(qty),
                            step_up_side=("yes" if step_up else None),
                        ))
                        my_yes_px = target
                        if reserves_cash:
                            avail_bp = max(0.0, avail_bp - target * qty)

    # ------------------------------------------------- 4. NO side (ESPN-anchored)
    no_eff_bid = max(no_eff_bid_base, my_yes_px) if my_yes_px is not None else no_eff_bid_base
    if allow_no:
        f_no = 1.0 - fair.prob_yes
        base_no = _floor_cent(f_no - depth)
        cap_no = min(cfg.max_price, _floor_cent(f_no - depth + front))

        def _no_valid(no_px: float) -> bool:
            yes_ask_px = round(1.0 - no_px, 2)
            if no_px < cfg.min_price - 1e-9 or no_px > cap_no + 1e-9 or no_px > cfg.max_price + 1e-9:
                return False
            if yes_ask_px - no_eff_bid < cfg.min_spread - 1e-9:
                return False
            if bid is not None and yes_ask_px <= bid + 1e-9:
                return False
            return True

        if bot_buy_no:
            ordered = sorted(bot_buy_no, key=lambda o: o.price)  # lowest YES ask = highest NO bid
            primary = ordered[0]
            for extra in ordered[1:]:
                actions.append(Action("cancel", market_key, "duplicate_buy_no", order=extra))

            if no_spread <= cfg.cancel_spread + 1e-9:
                actions.append(Action("cancel", market_key, f"spread_narrowed({no_spread:.2f})", order=primary))
            elif pos_usd >= cfg.max_market_notional - 1e-6:
                actions.append(Action("cancel", market_key, "max_position_reached", order=primary))
            elif cap_no < cfg.min_price - 1e-9:
                actions.append(Action("cancel", market_key, f"no_below_min(fair_no={f_no:.2f})", order=primary))
            else:
                comp_ask = clean_bk.best_ask(min_sz)[0]
                comp_no = round(1.0 - comp_ask, 2) if comp_ask is not None else None
                cur_no = round(1.0 - primary.price, 2)
                desired_no = cur_no
                step_up = False

                if cur_no < base_no - 1e-9 or cur_no > cap_no + 1e-9 or not _no_valid(cur_no):
                    desired_no = base_no
                    if comp_no is not None and comp_no >= base_no - 1e-9:
                        base_yes_ask = round(1.0 - base_no, 4)
                        above_usd = clean_bk.no_notional_above(base_yes_ask + 0.005)
                        above_qty = clean_bk.no_qty_above(base_yes_ask + 0.005)
                        if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                            desired_no = min(round(comp_no + 0.01, 2), cap_no)
                            step_up = desired_no > base_no + 1e-9
                elif comp_no is not None and comp_no > cur_no + 1e-9:
                    above_usd = clean_bk.no_notional_above(primary.price)
                    above_qty = clean_bk.no_qty_above(primary.price)
                    if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                        desired_no = min(round(comp_no + 0.01, 2), cap_no)
                        step_up = desired_no > base_no + 1e-9
                elif comp_no is not None and abs(comp_no - cur_no) <= 1e-9:
                    desired_no = cur_no
                else:
                    ideal_no = base_no
                    if comp_no is not None and comp_no >= base_no - 1e-9:
                        base_yes_ask = round(1.0 - base_no, 4)
                        above_usd = clean_bk.no_notional_above(base_yes_ask + 0.005)
                        above_qty = clean_bk.no_qty_above(base_yes_ask + 0.005)
                        if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                            ideal_no = min(round(comp_no + 0.01, 2), cap_no)
                    if ideal_no < cur_no - 1e-9 and (now_ts - no_step_up_ts) < cfg.pullback_cooldown_sec:
                        desired_no = cur_no
                    else:
                        desired_no = ideal_no

                if not _no_valid(desired_no):
                    actions.append(Action(
                        "cancel", market_key,
                        f"no_invalid(no_px={desired_no:.2f},fair_no={f_no:.2f},bid={no_eff_bid:.2f})",
                        order=primary,
                    ))
                else:
                    new_qty = primary.remaining_qty
                    need_shrink = (not reserves_cash) and (new_qty * desired_no > avail_bp + 1e-6)
                    if need_shrink:
                        new_qty = float(int(max(0.0, avail_bp - 0.05) / desired_no))
                    if new_qty < 1.0 - 1e-9 and need_shrink:
                        actions.append(Action("cancel", market_key, "insufficient_buying_power", order=primary))
                    elif abs(desired_no - cur_no) >= 0.01 - 1e-9 or need_shrink:
                        new_yes_ask = round(1.0 - desired_no, 2)
                        actions.append(Action(
                            "modify_buy", market_key,
                            f"reprice_no({cur_no:.2f}->{desired_no:.2f},fair_no={f_no:.2f}[{fair.source}])",
                            price=new_yes_ask, qty=new_qty, order=primary,
                            step_up_side=("no" if step_up else None),
                        ))

        elif (
            (is_candidate or has_no)
            and not manual_buy_no
            and hours_to_kickoff is not None and hours_to_kickoff > cfg.min_open_hours
            and no_spread >= cfg.min_spread - 1e-9
            and cap_no >= cfg.min_price - 1e-9
        ):
            rem_cap = cfg.max_market_notional - pos_usd
            budget = min(cfg.slice_notional, rem_cap, max(0.0, avail_bp - 0.05))
            if rem_cap >= 1.0 and budget >= 2.0:
                comp_no = round(1.0 - ask, 2) if ask is not None else None
                target_no = base_no
                step_up = False
                if comp_no is not None and comp_no >= base_no - 1e-9:
                    base_yes_ask = round(1.0 - base_no, 4)
                    above_usd = clean_bk.no_notional_above(base_yes_ask + 0.005)
                    above_qty = clean_bk.no_qty_above(base_yes_ask + 0.005)
                    if above_usd >= cfg.min_outbid_notional - 1e-9 and above_qty >= cfg.min_outbid_qty - 1e-9:
                        target_no = min(round(comp_no + 0.01, 2), cap_no)
                        step_up = target_no > base_no + 1e-9
                if _no_valid(target_no):
                    target_yes_ask = round(1.0 - target_no, 2)
                    qty = int(budget / target_no)
                    if qty >= 1:
                        actions.append(Action(
                            "place_buy_no", market_key,
                            f"new_no(fair_no={f_no:.2f}[{fair.source}],disc={f_no - target_no:.2f},spd={target_yes_ask - no_eff_bid:.2f})",
                            price=target_yes_ask, qty=float(qty),
                            step_up_side=("no" if step_up else None),
                        ))

    # ------------------------------------------------- 5. Passive Maker Take-Profit Sell (above ESPN fair)
    if cfg.enable_take_profit and (has_yes or has_no):
        sell_markup = cfg.sell_markup_dk if fair.source == "dk" else cfg.sell_markup_pred
        min_tp_prof = cfg.min_tp_profit_dk if fair.source == "dk" else cfg.min_tp_profit_pred

        if has_yes:
            f_yes = fair.prob_yes
            floor_fair = _ceil_cent(f_yes + sell_markup)
            floor_cost = _ceil_cent(pos.avg_price + min_tp_prof) if pos.avg_price is not None else 0.01
            tp_px = max(floor_fair, floor_cost)
            if bid is not None and tp_px <= bid + 1e-9:
                tp_px = round(bid + 0.01, 2)
            tp_px = min(0.99, tp_px)
            tp_valid = (tp_px >= floor_cost - 1e-9) and (bid is None or tp_px > bid + 1e-9)
            tp_qty = math.floor(max(0.0, pos.qty - manual_sell_yes_qty) * 100 + 1e-6) / 100.0

            if bot_sell_yes:
                ordered = sorted(bot_sell_yes, key=lambda o: o.price)
                primary = ordered[0]
                for extra in ordered[1:]:
                    actions.append(Action("cancel", market_key, "duplicate_sell_yes", order=extra))
                if not tp_valid or tp_qty < 1.0 - 1e-9:
                    actions.append(Action("cancel", market_key, "tp_yes_invalid", order=primary))
                else:
                    cur_px = round(primary.price, 2)
                    px_moved = abs(tp_px - cur_px) >= cfg.sell_reprice_tol - 1e-9
                    qty_moved = abs(tp_qty - primary.remaining_qty) >= 1.0 - 1e-9
                    cross_risk = (bid is not None and cur_px <= bid + 1e-9)
                    if px_moved or qty_moved or cross_risk:
                        actions.append(Action(
                            "modify_sell", market_key,
                            f"tp_yes({cur_px:.2f}->{tp_px:.2f},qty={tp_qty:g},fair={f_yes:.2f}[{fair.source}])",
                            price=tp_px, qty=tp_qty, order=primary,
                        ))
            elif tp_valid and tp_qty >= 1.0 - 1e-9:
                actions.append(Action(
                    "place_sell_yes", market_key,
                    f"tp_yes(fair={f_yes:.2f}[{fair.source}],avg={pos.avg_price or 0:.2f})",
                    price=tp_px, qty=tp_qty,
                ))

        elif has_no:
            f_no = 1.0 - fair.prob_yes
            floor_fair = _ceil_cent(f_no + sell_markup)
            floor_cost = _ceil_cent(pos.avg_price + min_tp_prof) if pos.avg_price is not None else 0.01
            tp_no_px = min(0.99, max(floor_fair, floor_cost))
            tp_yes_bid = round(1.0 - tp_no_px, 2)
            if ask is not None and tp_yes_bid >= ask - 1e-9:
                tp_yes_bid = round(ask - 0.01, 2)
            tp_yes_bid = max(0.01, tp_yes_bid)
            eff_no_px = round(1.0 - tp_yes_bid, 2)
            tp_valid = (eff_no_px >= floor_cost - 1e-9) and (ask is None or tp_yes_bid < ask - 1e-9)
            tp_qty = math.floor(max(0.0, abs(pos.qty) - manual_sell_no_qty) * 100 + 1e-6) / 100.0

            if bot_sell_no:
                ordered = sorted(bot_sell_no, key=lambda o: -o.price)
                primary = ordered[0]
                for extra in ordered[1:]:
                    actions.append(Action("cancel", market_key, "duplicate_sell_no", order=extra))
                if not tp_valid or tp_qty < 1.0 - 1e-9:
                    actions.append(Action("cancel", market_key, "tp_no_invalid", order=primary))
                else:
                    cur_yes_bid = round(primary.price, 2)
                    px_moved = abs(tp_yes_bid - cur_yes_bid) >= cfg.sell_reprice_tol - 1e-9
                    qty_moved = abs(tp_qty - primary.remaining_qty) >= 1.0 - 1e-9
                    cross_risk = (ask is not None and cur_yes_bid >= ask - 1e-9)
                    if px_moved or qty_moved or cross_risk:
                        actions.append(Action(
                            "modify_sell", market_key,
                            f"tp_no({1 - cur_yes_bid:.2f}->{eff_no_px:.2f},qty={tp_qty:g},fair_no={f_no:.2f}[{fair.source}])",
                            price=tp_yes_bid, qty=tp_qty, order=primary,
                        ))
            elif tp_valid and tp_qty >= 1.0 - 1e-9:
                actions.append(Action(
                    "place_sell_no", market_key,
                    f"tp_no(fair_no={f_no:.2f}[{fair.source}],no_avg={pos.avg_price or 0:.2f})",
                    price=tp_yes_bid, qty=tp_qty,
                ))

    return actions
