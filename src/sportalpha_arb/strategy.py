"""Stateless V1 two-sided (YES + NO) wide-spread decision engine.

Pure functions only (no I/O, no persistence). Every cycle reconciles directly
against live exchange balances, open orders, positions, and order books.

Time windows relative to kickoff:
  - hours <= manual_window_hours (0.5h, incl. in-play): hands-off (manual live bets)
  - manual_window_hours < hours <= force_exit_hours (1.5h): cancel buys & force IOC close
  - hours > force_exit_hours: normal two-sided quoting & spread-closed exits
"""
from __future__ import annotations

from dataclasses import dataclass

from .exec_types import Book, OpenOrder, Position


@dataclass
class StrategyConfig:
    min_spread: float = 0.15            # required ask - bid to quote / chase
    close_spread: float = 0.05          # ask - bid <= this -> IOC close
    force_exit_hours: float = 1.5       # (manual_window_hours, 1.5h] -> cancel buys & force close
    manual_window_hours: float = 0.5    # <= 0.5h before kickoff (or live) -> hands-off
    min_open_hours: float = 2.0         # only open brand-new buys > 2h before kickoff
    slice_notional: float = 10.0        # USD per buy order slice
    max_market_notional: float = 30.0   # max USD position cost per market
    min_price: float = 0.10             # floor for side buy price (YES px or NO px)
    max_price: float = 0.90             # ceiling for last price (max side buy px = max_price - 0.05)
    min_level_size: float = 1.0         # ignore fractional dust levels < 1 share
    min_outbid_notional: float = 10.0   # only reprice if competing bids strictly ahead total >= $10
    min_last_discount: float = 0.06     # side buy price must be at least 6c below side's last trade
    empty_bid_offset: float = 0.20      # when side bid is empty: opposite_ask - 0.20
    empty_bid_last_discount: float = 0.05  # when side bid is empty: also <= side_last - 0.05


@dataclass
class Action:
    kind: str                           # "place_buy_yes" | "place_buy_no" | "modify_buy" | "cancel" | "sell_yes_ioc" | "sell_no_ioc" | "warn"
    market_key: str
    reason: str
    price: float | None = None          # always YES-anchored (for NO orders, NO price = 1 - price)
    qty: float | None = None
    order: OpenOrder | None = None


def _pos_cost(pos: Position | None, book: Book) -> float:
    if pos is None or abs(pos.qty) < 1e-6:
        return 0.0
    if pos.cost is not None and pos.cost > 0:
        return pos.cost
    if pos.avg_price is not None and pos.avg_price > 0:
        return abs(pos.qty) * pos.avg_price
    ref = (book.last if pos.qty > 0 else (1.0 - book.last)) if book.last is not None else 0.50
    return abs(pos.qty) * ref


def _yes_bid_allowed(yes_px: float, eff_ask: float, last: float | None, cfg: StrategyConfig) -> bool:
    max_bid = round(cfg.max_price - 0.05, 4)
    if yes_px < cfg.min_price - 1e-9 or yes_px > max_bid + 1e-9:
        return False
    if eff_ask - yes_px < cfg.min_spread - 1e-9:
        return False
    if last is not None and yes_px > last - cfg.min_last_discount + 1e-9:
        return False
    return True


def _no_bid_allowed(yes_ask_px: float, eff_bid: float, last: float | None, cfg: StrategyConfig) -> bool:
    """Validate buying NO at `no_px = 1 - yes_ask_px` (resting on YES ask)."""
    no_px = round(1.0 - yes_ask_px, 4)
    max_bid = round(cfg.max_price - 0.05, 4)
    if no_px < cfg.min_price - 1e-9 or no_px > max_bid + 1e-9:
        return False
    if yes_ask_px - eff_bid < cfg.min_spread - 1e-9:
        return False
    # no_px <= no_last - min_last_discount  <=>  yes_ask_px >= last + min_last_discount
    if last is not None and yes_ask_px < last + cfg.min_last_discount - 1e-9:
        return False
    return True


def decide_market(
    market_key: str,
    hours_to_kickoff: float | None,
    book: Book,
    pos: Position | None,
    open_orders: list[OpenOrder],
    buying_power: float,
    cfg: StrategyConfig,
    is_candidate: bool,
    reserves_cash: bool = False,
    syn_bid: float | None = None,
    syn_ask: float | None = None,
) -> list[Action]:
    """Return ordered list of actions for a single market on the current tick."""
    actions: list[Action] = []

    # ------------------------------------------------- 0. Manual live-bet window (<= 0.5h)
    if hours_to_kickoff is not None and hours_to_kickoff <= cfg.manual_window_hours:
        return actions

    min_sz = cfg.min_level_size
    bid, bsz = book.best_bid(min_sz)
    ask, asz = book.best_ask(min_sz)
    eff_bid = 0.01 if bid is None else bid
    eff_ask = 0.99 if ask is None else ask
    # Sibling-constrained effective bounds for entry/chase (never used to fake IOC exit)
    yes_eff_ask = min(eff_ask, syn_ask) if syn_ask is not None else eff_ask
    no_eff_bid_base = max(eff_bid, syn_bid) if syn_bid is not None else eff_bid
    yes_spread = yes_eff_ask - eff_bid
    no_spread = eff_ask - no_eff_bid_base

    bot_buy_yes = [o for o in open_orders if o.side == "buy_yes" and o.is_bot]
    bot_buy_no = [o for o in open_orders if o.side == "buy_no" and o.is_bot]
    bot_buys = bot_buy_yes + bot_buy_no
    manual_buy_yes = [o for o in open_orders if o.side == "buy_yes" and not o.is_bot]
    manual_buy_no = [o for o in open_orders if o.side == "buy_no" and not o.is_bot]

    in_force_exit = (hours_to_kickoff is not None
                     and cfg.manual_window_hours < hours_to_kickoff <= cfg.force_exit_hours)
    has_yes = pos is not None and pos.qty > 1e-6
    has_no = pos is not None and pos.qty < -1e-6

    # ------------------------------------------------- 1. Force-exit window (0.5h .. 1.5h]
    if in_force_exit:
        for o in bot_buys:
            actions.append(Action("cancel", market_key, "force_exit_window", order=o))
        if has_yes and pos.available_qty > 1e-6:
            if bid is not None:
                actions.append(Action("sell_yes_ioc", market_key, "force_exit_pre_kickoff",
                                      price=round(bid, 2), qty=pos.available_qty))
            else:
                actions.append(Action("warn", market_key, "force_exit_pre_kickoff:no_bid",
                                      qty=pos.available_qty))
        elif has_no and pos.available_qty > 1e-6:
            if ask is not None:
                actions.append(Action("sell_no_ioc", market_key, "force_exit_pre_kickoff",
                                      price=round(ask, 2), qty=pos.available_qty))
            else:
                actions.append(Action("warn", market_key, "force_exit_pre_kickoff:no_ask",
                                      qty=pos.available_qty))
        return actions

    # ------------------------------------------------- 2. Spread-closed exit (YES or NO)
    if has_yes or has_no:
        tight_book = (bid is not None and ask is not None
                      and (ask - bid) <= cfg.close_spread + 1e-9
                      and (bsz or 0.0) >= min_sz and (asz or 0.0) >= min_sz)
        if tight_book:
            reason = f"spread_closed({ask - bid:.2f})"
            for o in bot_buys:
                actions.append(Action("cancel", market_key, f"exit:{reason}", order=o))
            if has_yes and pos.available_qty > 1e-6:
                actions.append(Action("sell_yes_ioc", market_key, reason,
                                      price=round(bid, 2), qty=pos.available_qty))
            elif has_no and pos.available_qty > 1e-6:
                actions.append(Action("sell_no_ioc", market_key, reason,
                                      price=round(ask, 2), qty=pos.available_qty))
            return actions

    # Never keep open buy orders on the OPPOSITE side of an existing position
    allow_yes = not has_no
    allow_no = not has_yes
    if not allow_yes:
        for o in bot_buy_yes:
            actions.append(Action("cancel", market_key, "holding_no_cancel_yes", order=o))
        bot_buy_yes = []
    if not allow_no:
        for o in bot_buy_no:
            actions.append(Action("cancel", market_key, "holding_yes_cancel_no", order=o))
        bot_buy_no = []

    pos_usd = _pos_cost(pos, book)
    avail_bp = buying_power
    my_yes_px: float | None = None

    # ------------------------------------------------- 3. YES side (manage or open)
    if allow_yes:
        if bot_buy_yes:
            if yes_spread < cfg.min_spread - 1e-9:
                for o in bot_buy_yes:
                    actions.append(Action("cancel", market_key, f"spread_narrowed({yes_spread:.2f})", order=o))
            elif pos_usd >= cfg.max_market_notional - 1e-6:
                for o in bot_buy_yes:
                    actions.append(Action("cancel", market_key, "max_position_reached", order=o))
            else:
                ordered = sorted(bot_buy_yes, key=lambda o: -o.price)
                primary = ordered[0]
                for extra in ordered[1:]:
                    actions.append(Action("cancel", market_key, "duplicate_buy_yes", order=extra))
                if not _yes_bid_allowed(primary.price, yes_eff_ask, None, cfg):
                    actions.append(Action("cancel", market_key,
                                          f"yes_over_sibling_cap(px={primary.price:.2f},cap={yes_eff_ask:.2f})",
                                          order=primary))
                else:
                    my_yes_px = primary.price
                    comp_bid = book.other_best_bid(primary.price, primary.remaining_qty, min_sz)
                    if comp_bid is not None and comp_bid > primary.price + 1e-9:
                        above_usd = book.notional_above(primary.price)
                        if above_usd >= cfg.min_outbid_notional - 1e-9:
                            new_px = round(comp_bid + 0.01, 2)
                            # Ignore min_last_discount if our own fill moved last to our avg_price
                            last_chk = (None if (has_yes and pos.avg_price is not None
                                                 and book.last is not None
                                                 and abs(book.last - pos.avg_price) <= 0.02 + 1e-9)
                                        else book.last)
                            if _yes_bid_allowed(new_px, yes_eff_ask, last_chk, cfg) and (
                                not has_yes or pos.avg_price is None or new_px <= pos.avg_price + 0.02 + 1e-9
                            ):
                                actions.append(Action("modify_buy", market_key,
                                                      f"outbid_yes({primary.price:.2f}->{new_px:.2f},above=${above_usd:.1f})",
                                                      price=new_px, qty=primary.remaining_qty, order=primary))
                                my_yes_px = new_px
                            else:
                                actions.append(Action("cancel", market_key,
                                                      f"outbid_yes_over_cap(comp={comp_bid:.2f},ask={yes_eff_ask:.2f})",
                                                      order=primary))
                                my_yes_px = None
        elif ((is_candidate or has_yes) and not manual_buy_yes
              and hours_to_kickoff is not None and hours_to_kickoff > cfg.min_open_hours
              and yes_spread >= cfg.min_spread - 1e-9):
            rem_cap = cfg.max_market_notional - pos_usd
            budget = min(cfg.slice_notional, rem_cap)
            if rem_cap >= 1.0 and avail_bp >= budget - 1e-6:
                if bid is not None:
                    target = round(bid + 0.01, 2)
                else:
                    anchors = []
                    if yes_eff_ask < 0.99:
                        anchors.append(yes_eff_ask - cfg.empty_bid_offset)
                    if book.last is not None:
                        anchors.append(book.last - max(cfg.empty_bid_last_discount, cfg.min_last_discount))
                    target = round(min(anchors), 2) if anchors else None
                # If we already hold YES and our own fill set book.last ≈ avg_price,
                # allow topping up at/below our entry price instead of self-blocking on min_last_discount.
                own_fill_last = (has_yes and pos.avg_price is not None
                                 and book.last is not None
                                 and abs(book.last - pos.avg_price) <= 0.02 + 1e-9)
                last_chk = None if own_fill_last else book.last
                if (target is not None
                        and _yes_bid_allowed(target, yes_eff_ask, last_chk, cfg)
                        and (not own_fill_last or target <= pos.avg_price + 0.01 + 1e-9)):
                    qty = int(budget / target)
                    if qty >= 1:
                        actions.append(Action("place_buy_yes", market_key,
                                              f"new_yes(ask={yes_eff_ask:.2f},spd={yes_eff_ask - target:.2f})",
                                              price=target, qty=float(qty)))
                        my_yes_px = target
                        if reserves_cash:
                            avail_bp = max(0.0, avail_bp - target * qty)

    # ------------------------------------------------- 4. NO side (manage or open)
    # Effective YES bid floor so our NO order stays >= min_spread away from siblings & our own YES bid
    no_eff_bid = max(no_eff_bid_base, my_yes_px) if my_yes_px is not None else no_eff_bid_base
    if allow_no:
        if bot_buy_no:
            if no_spread < cfg.min_spread - 1e-9:
                for o in bot_buy_no:
                    actions.append(Action("cancel", market_key, f"spread_narrowed({no_spread:.2f})", order=o))
            elif pos_usd >= cfg.max_market_notional - 1e-6:
                for o in bot_buy_no:
                    actions.append(Action("cancel", market_key, "max_position_reached", order=o))
            else:
                ordered = sorted(bot_buy_no, key=lambda o: o.price)  # lowest YES ask = highest NO bid
                primary = ordered[0]
                for extra in ordered[1:]:
                    actions.append(Action("cancel", market_key, "duplicate_buy_no", order=extra))
                if not _no_bid_allowed(primary.price, no_eff_bid, None, cfg):
                    actions.append(Action("cancel", market_key,
                                          f"no_over_sibling_cap(no_px={1 - primary.price:.2f},bid={no_eff_bid:.2f})",
                                          order=primary))
                else:
                    comp_ask = book.other_best_ask(primary.price, primary.remaining_qty, min_sz)
                    if comp_ask is not None and comp_ask < primary.price - 1e-9:
                        above_usd = book.no_notional_above(primary.price)
                        if above_usd >= cfg.min_outbid_notional - 1e-9:
                            new_yes_ask = round(comp_ask - 0.01, 2)
                            last_no = (1.0 - book.last) if book.last is not None else None
                            own_fill_last = (has_no and pos.avg_price is not None
                                             and last_no is not None
                                             and abs(last_no - pos.avg_price) <= 0.02 + 1e-9)
                            last_chk = None if own_fill_last else book.last
                            if _no_bid_allowed(new_yes_ask, no_eff_bid, last_chk, cfg) and (
                                not own_fill_last or (1.0 - new_yes_ask) <= pos.avg_price + 0.02 + 1e-9
                            ):
                                actions.append(Action("modify_buy", market_key,
                                                      f"outbid_no({1 - primary.price:.2f}->{1 - new_yes_ask:.2f},above=${above_usd:.1f})",
                                                      price=new_yes_ask, qty=primary.remaining_qty, order=primary))
                            else:
                                actions.append(Action("cancel", market_key,
                                                      f"outbid_no_over_cap(comp_no={1 - comp_ask:.2f},bid={no_eff_bid:.2f})",
                                                      order=primary))
        elif ((is_candidate or has_no) and not manual_buy_no
              and hours_to_kickoff is not None and hours_to_kickoff > cfg.min_open_hours
              and no_spread >= cfg.min_spread - 1e-9):
            rem_cap = cfg.max_market_notional - pos_usd
            budget = min(cfg.slice_notional, rem_cap)
            if rem_cap >= 1.0 and avail_bp >= budget - 1e-6:
                if ask is not None:
                    target_yes_ask = round(ask - 0.01, 2)
                else:
                    anchors = []
                    if no_eff_bid > 0.01:
                        anchors.append(no_eff_bid + cfg.empty_bid_offset)
                    if book.last is not None:
                        anchors.append(book.last + max(cfg.empty_bid_last_discount, cfg.min_last_discount))
                    target_yes_ask = round(max(anchors), 2) if anchors else None
                last_no = (1.0 - book.last) if book.last is not None else None
                own_fill_last = (has_no and pos.avg_price is not None
                                 and last_no is not None
                                 and abs(last_no - pos.avg_price) <= 0.02 + 1e-9)
                last_chk = None if own_fill_last else book.last
                if (target_yes_ask is not None
                        and _no_bid_allowed(target_yes_ask, no_eff_bid, last_chk, cfg)
                        and (not own_fill_last or (1.0 - target_yes_ask) <= pos.avg_price + 0.01 + 1e-9)):
                    no_cost = round(1.0 - target_yes_ask, 4)
                    qty = int(budget / no_cost)
                    if qty >= 1:
                        actions.append(Action("place_buy_no", market_key,
                                              f"new_no(no_px={no_cost:.2f},spd={target_yes_ask - no_eff_bid:.2f})",
                                              price=target_yes_ask, qty=float(qty)))

    return actions
