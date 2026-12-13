"""Stateless V1 wide-spread market-making decision engine.

Pure functions only (no I/O, no persistence). Every cycle reconciles directly
against live exchange balances, orders, positions, and order books.
"""
from __future__ import annotations

from dataclasses import dataclass

from .exec_types import Book, OpenOrder, Position


@dataclass
class StrategyConfig:
    min_spread: float = 0.15            # required ask - bid to quote / chase
    close_spread: float = 0.05          # ask - bid <= this -> IOC sell close
    force_exit_hours: float = 2.0       # <= 2h before kickoff -> cancel buys & force IOC sell
    min_open_hours: float = 4.0         # only open brand-new buys > 4h before kickoff
    slice_notional: float = 10.0        # USD per buy order slice
    max_market_notional: float = 30.0   # max USD position cost per market
    min_price: float = 0.10             # floor for bid / last price
    max_price: float = 0.90             # ceiling for last price (max bid = max_price - 0.05)
    min_level_size: float = 1.0         # ignore fractional dust levels < 1 share
    min_outbid_notional: float = 10.0   # only reprice if bids strictly above us total >= $10
    empty_bid_offset: float = 0.20      # when bid is empty: ask - 0.20
    empty_bid_last_discount: float = 0.05  # when bid is empty: also <= last - 0.05


@dataclass
class Action:
    kind: str                           # "place_buy" | "modify_buy" | "cancel" | "sell_ioc" | "warn"
    market_key: str
    reason: str
    price: float | None = None
    qty: float | None = None
    order: OpenOrder | None = None


def _pos_cost(pos: Position | None, book: Book) -> float:
    if pos is None or pos.qty <= 0:
        return 0.0
    if pos.cost is not None and pos.cost > 0:
        return pos.cost
    ref = pos.avg_price or book.last or 0.50
    return pos.qty * ref


def _bid_allowed(px: float, eff_ask: float, last: float | None, cfg: StrategyConfig) -> bool:
    max_bid = round(cfg.max_price - 0.05, 4)
    if px < cfg.min_price - 1e-9 or px > max_bid + 1e-9:
        return False
    if eff_ask - px < cfg.min_spread - 1e-9:
        return False
    if last is not None and px > last + 1e-9:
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
) -> list[Action]:
    """Return ordered list of actions for a single market on the current tick."""
    actions: list[Action] = []
    min_sz = cfg.min_level_size
    bid, bsz = book.best_bid(min_sz)
    ask, _ = book.best_ask(min_sz)
    eff_ask = 0.99 if ask is None else ask
    spread = (0.99 if ask is None else ask) - (0.01 if bid is None else bid)

    bot_buys = [o for o in open_orders if o.side == "buy" and o.is_bot]
    manual_buys = [o for o in open_orders if o.side == "buy" and not o.is_bot]

    near_kickoff = hours_to_kickoff is not None and hours_to_kickoff <= cfg.force_exit_hours

    # ------------------------------------------------------------------ 1. Exit / close
    if pos is not None and pos.qty > 1e-6:
        tight_book = (bid is not None and ask is not None
                      and (ask - bid) <= cfg.close_spread + 1e-9
                      and (bsz or 0.0) >= min_sz)
        if tight_book or near_kickoff:
            reason = "force_exit_pre_kickoff" if near_kickoff else f"spread_closed({ask - bid:.2f})"
            for o in bot_buys:
                actions.append(Action("cancel", market_key, f"exit:{reason}", order=o))
            if pos.available_qty > 1e-6:
                if bid is not None:
                    actions.append(Action("sell_ioc", market_key, reason,
                                          price=round(bid, 2), qty=pos.available_qty))
                else:
                    actions.append(Action("warn", market_key, f"{reason}:no_bid_available",
                                          qty=pos.available_qty))
            return actions

    # ------------------------------------------------------------------ 2. Manage resting buys
    pos_usd = _pos_cost(pos, book)
    if bot_buys:
        if near_kickoff:
            for o in bot_buys:
                actions.append(Action("cancel", market_key, "pre_kickoff_cancel", order=o))
            return actions
        if spread < cfg.min_spread - 1e-9:
            for o in bot_buys:
                actions.append(Action("cancel", market_key, f"spread_narrowed({spread:.2f})", order=o))
            return actions
        if pos_usd >= cfg.max_market_notional - 1e-6:
            for o in bot_buys:
                actions.append(Action("cancel", market_key, "max_position_reached", order=o))
            return actions

        # Keep highest bot buy; cancel any duplicate extras
        bot_buys_sorted = sorted(bot_buys, key=lambda o: -o.price)
        primary = bot_buys_sorted[0]
        for extra in bot_buys_sorted[1:]:
            actions.append(Action("cancel", market_key, "duplicate_buy", order=extra))

        comp_bid = book.other_best_bid(primary.price, primary.remaining_qty, min_sz)
        if comp_bid is not None and comp_bid > primary.price + 1e-9:
            above_usd = book.notional_above(primary.price)
            if above_usd >= cfg.min_outbid_notional - 1e-9:
                new_px = round(comp_bid + 0.01, 2)
                if _bid_allowed(new_px, eff_ask, book.last, cfg):
                    actions.append(Action("modify_buy", market_key,
                                          f"outbid({primary.price:.2f}->{new_px:.2f},above=${above_usd:.1f})",
                                          price=new_px, qty=primary.remaining_qty, order=primary))
                else:
                    actions.append(Action("cancel", market_key,
                                          f"outbid_over_cap(comp={comp_bid:.2f},ask={eff_ask:.2f},above=${above_usd:.1f})",
                                          order=primary))
        return actions

    # ------------------------------------------------------------------ 3. Open / top-up buy
    if not is_candidate or manual_buys:
        return actions
    if hours_to_kickoff is None or hours_to_kickoff <= cfg.min_open_hours:
        return actions
    if spread < cfg.min_spread - 1e-9:
        return actions
    remaining_cap = cfg.max_market_notional - pos_usd
    if remaining_cap < 1.0:
        return actions

    budget = min(cfg.slice_notional, remaining_cap)
    if buying_power < budget - 1e-6:
        return actions

    if bid is not None:
        target = round(bid + 0.01, 2)
    else:
        anchors = []
        if ask is not None:
            anchors.append(ask - cfg.empty_bid_offset)
        if book.last is not None:
            anchors.append(book.last - cfg.empty_bid_last_discount)
        if not anchors:
            return actions
        target = round(min(anchors), 2)

    if not _bid_allowed(target, eff_ask, book.last, cfg):
        return actions

    qty = int(budget / target)
    if qty < 1:
        return actions

    actions.append(Action("place_buy", market_key,
                          f"new_bid(ask={eff_ask:.2f},spd={eff_ask - target:.2f})",
                          price=target, qty=float(qty)))
    return actions
