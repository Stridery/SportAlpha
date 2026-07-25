"""Normalized event types shared across venues.

Everything is normalized to an *implied probability in [0, 1]* for a single
outcome ("does this outcome happen?"), so Kalshi and Polymarket numbers are
directly comparable once a pair is configured correctly.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class BookTop:
    """Full book for one outcome on one venue (prices as prob [0,1], sizes shares).

    `bids`/`asks` are the FULL level lists (UNSORTED) — a strategy sorts + sweeps
    them ONLY when the cheap top-of-book gate shows a potential edge. Top-of-book
    (bid/ask/sizes) is computed once here (O(N) max/min) for that gate and for
    display/lead-lag, so no-opportunity ticks never pay for a sort.
    """
    venue: str            # "kalshi" | "poly"
    pair: str             # pairing name from config
    instrument: str       # kalshi market_ticker OR poly slug
    bids: list            # [(price, size)] UNSORTED
    asks: list            # [(price, size)] UNSORTED
    recv_ts: float        # unified wall clock (epoch seconds) when we received it
    mono_ns: int          # monotonic ordering key
    src_ts: Optional[float] = None  # venue-provided timestamp, if the message carried one
    # top-of-book, computed once in __post_init__
    bid: Optional[float] = field(default=None, init=False)
    bid_size: Optional[float] = field(default=None, init=False)
    ask: Optional[float] = field(default=None, init=False)
    ask_size: Optional[float] = field(default=None, init=False)

    def __post_init__(self):
        if self.bids:
            self.bid, self.bid_size = max(self.bids, key=lambda x: x[0])  # highest bid
        if self.asks:
            self.ask, self.ask_size = min(self.asks, key=lambda x: x[0])  # lowest ask


@dataclass
class PairState:
    """Latest known book from each venue for one configured pair."""
    pair: str
    kalshi: Optional[BookTop] = None
    poly: Optional[BookTop] = None


@dataclass
class Opportunity:
    """A detected opportunity at one instant, returned by a strategy's evaluate()."""
    kind: str                 # "hedge"
    pair: str
    edge: float               # total profit ($)
    shares: Optional[float]   # total executable size across all edge-positive levels
    label: str                # human-readable combo + prices/shares
    # execution plan for the winning combo (None for detectors that don't trade).
    # Consumed by the two-leg dry-run simulation and, later, real ordering. Keys:
    #   poly_side, poly_price, poly_limit, kalshi_side, kalshi_shares, kalshi_limit.
    plan: Optional[dict] = None
