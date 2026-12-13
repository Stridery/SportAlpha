"""Shared dataclasses for live execution (stateless, exchange-reconciled)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Book:
    """Multi-level YES/LONG order book snapshot for one market."""

    bids: list[tuple[float, float]] = field(default_factory=list)    # (price, size), any order
    offers: list[tuple[float, float]] = field(default_factory=list)  # (price, size), any order
    last: float | None = None

    def best_bid(self, min_size: float = 0.0) -> tuple[float | None, float | None]:
        return _best(self.bids, max, min_size)

    def best_ask(self, min_size: float = 0.0) -> tuple[float | None, float | None]:
        return _best(self.offers, min, min_size)

    def spread(self, min_size: float = 0.0) -> float:
        bid, _ = self.best_bid(min_size)
        ask, _ = self.best_ask(min_size)
        return (0.99 if ask is None else ask) - (0.01 if bid is None else bid)

    def other_best_bid(self, my_price: float, my_qty: float, min_size: float = 0.0) -> float | None:
        """Highest bid price after removing our own resting order quantity."""
        by_px: dict[float, float] = {}
        for px, qty in self.bids:
            if qty > 0:
                k = round(px, 4)
                by_px[k] = by_px.get(k, 0.0) + qty
        mk = round(my_price, 4)
        if mk in by_px:
            rem = by_px[mk] - my_qty
            if rem <= 1e-6:
                del by_px[mk]
            else:
                by_px[mk] = rem
        valid = [px for px, qty in by_px.items() if qty >= min_size and qty > 1e-6]
        return max(valid) if valid else None

    def notional_above(self, price: float) -> float:
        """Total USD notional (px * qty) of all YES bids strictly above `price`."""
        return sum(px * qty for px, qty in self.bids if px > price + 1e-9 and qty > 0)

    def other_best_ask(self, my_price: float, my_qty: float, min_size: float = 0.0) -> float | None:
        """Lowest YES ask price (= highest NO bid) after removing our own resting NO buy."""
        by_px: dict[float, float] = {}
        for px, qty in self.offers:
            if qty > 0:
                k = round(px, 4)
                by_px[k] = by_px.get(k, 0.0) + qty
        mk = round(my_price, 4)
        if mk in by_px:
            rem = by_px[mk] - my_qty
            if rem <= 1e-6:
                del by_px[mk]
            else:
                by_px[mk] = rem
        valid = [px for px, qty in by_px.items() if qty >= min_size and qty > 1e-6]
        return min(valid) if valid else None

    def no_notional_above(self, my_yes_ask: float) -> float:
        """Total USD notional ((1 - yes_ask) * qty) of all NO bids strictly better
        than our resting NO buy (i.e. YES offers strictly below `my_yes_ask`)."""
        return sum((1.0 - px) * qty for px, qty in self.offers if px < my_yes_ask - 1e-9 and qty > 0)


def _best(levels: list[tuple[float, float]], pick, min_size: float) -> tuple[float | None, float | None]:
    by_px: dict[float, float] = {}
    for px, qty in levels:
        if 0 < px < 1 and qty > 0:
            k = round(px, 4)
            by_px[k] = by_px.get(k, 0.0) + qty
    valid = [px for px, qty in by_px.items() if qty >= min_size]
    if not valid:
        return None, None
    best_px = pick(valid)
    return best_px, by_px[best_px]


@dataclass
class OpenOrder:
    order_id: str
    market_key: str
    side: str               # "buy_yes" | "buy_no" | "sell_yes" | "sell_no"
    price: float            # always YES-anchored price (NO price = 1.0 - price)
    remaining_qty: float
    filled_qty: float = 0.0
    is_bot: bool = True


@dataclass
class Position:
    market_key: str
    qty: float              # > 0 = LONG YES; < 0 = SHORT (LONG NO)
    available_qty: float    # positive magnitude available to close
    avg_price: float | None = None
    cost: float | None = None


@dataclass
class MarketMeta:
    venue: str
    key: str
    league: str
    game: str
    kickoff: datetime | None   # estimated kickoff UTC (Kalshi = occurrence - 2.5h; Poly = gameStartTime)
    last: float | None = None
    volume_total: float = 0.0
    siblings: list[str] = field(default_factory=list)  # mutually exclusive sibling market keys in same game


def sibling_bounds(
    sibling_quotes: list[tuple[float | None, float | None]],
    complete: bool = True,
) -> tuple[float | None, float | None]:
    """Derive no-arbitrage (syn_bid, syn_ask) bounds for an outcome from its
    mutually exclusive sibling outcomes in the same game (sum P(i) = 1).

      syn_ask = 1.0 - sum(sibling_bids)   (upper bound on YES price; valid even with partial bids)
      syn_bid = 1.0 - sum(sibling_asks)   (lower bound on YES price; only when all siblings have asks)
    """
    if not sibling_quotes:
        return None, None
    bid_sum = sum(b for b, _ in sibling_quotes if b is not None and 0 < b < 1)
    syn_ask = round(max(0.01, 1.0 - bid_sum), 4) if bid_sum > 0 else None

    syn_bid = None
    if complete and all(a is not None and 0 < a < 1 for _, a in sibling_quotes):
        ask_sum = sum(a for _, a in sibling_quotes if a is not None)
        if ask_sum < 0.99:
            syn_bid = round(min(0.99, 1.0 - ask_sum), 4)
    return syn_bid, syn_ask
