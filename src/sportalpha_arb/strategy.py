"""HedgeArb strategy (log-only, NO trading).

Interface:
  observe(state, now)  -> update internal history (no-op for hedge)
  evaluate(state, now) -> Opportunity | None  (PURE detection at instant `now`)

Buy both complementary sides across venues so one leg always pays $1. Two combos:
  1. Kalshi YES + Poly NO      2. Kalshi NO + Poly YES

Sizing sweeps the FULL book: we walk both buy-ladders cheapest-first, matching
shares while the marginal pair costs < max_cost — so shares/profit reflect the
whole executable opportunity, not just the top level. A cheap top-of-book gate
(top+top is the cheapest possible pairing) skips the sort+sweep on ticks with no
edge.
"""
from __future__ import annotations

from .events import Opportunity


def _inv(bids):
    """Buy-inverse ladder from an outcome bid ladder: buy ¬outcome @ (1 - bid).
    bids are desc by price, so (1 - price) comes out ascending (cheapest first)."""
    return [(1.0 - bp, bs) for bp, bs in bids]


def _sweep(A, B, max_cost):
    """A, B: buy ladders [(price, size), ...] ascending by price. Match shares
    pairwise (cheapest-with-cheapest) while the marginal pair costs < max_cost.
    Returns (total_shares, total_profit, worst_matched_cost)."""
    ia = ib = 0
    remA = A[0][1] if A else 0.0
    remB = B[0][1] if B else 0.0
    sh = profit = 0.0
    worst = None
    while ia < len(A) and ib < len(B):
        c = A[ia][0] + B[ib][0]
        if c >= max_cost:
            break
        q = min(remA, remB)
        if q <= 0:
            break
        sh += q
        profit += q * (1.0 - c)
        worst = c
        remA -= q
        remB -= q
        if remA <= 1e-9:
            ia += 1
            remA = A[ia][1] if ia < len(A) else 0.0
        if remB <= 1e-9:
            ib += 1
            remB = B[ib][1] if ib < len(B) else 0.0
    return sh, profit, worst


class HedgeArb:
    kind = "hedge"

    def __init__(self, max_cost: float = 0.95):
        self.max_cost = float(max_cost)

    def observe(self, state, now: float) -> None:
        pass

    def evaluate(self, state, now: float):
        k, p = state.kalshi, state.poly
        if k is None or p is None:
            return None
        # Cheap top-of-book GATE. top+top is the cheapest possible pairing, so if
        # it has no edge no deeper level can -> skip the sort + sweep entirely.
        c1 = (k.ask + (1.0 - p.bid)) if (k.ask is not None and p.bid is not None) else None
        c2 = ((1.0 - k.bid) + p.ask) if (k.bid is not None and p.ask is not None) else None
        g1 = c1 is not None and c1 < self.max_cost
        g2 = c2 is not None and c2 < self.max_cost
        if not (g1 or g2):
            return None
        cands = []
        if g1:  # buy Kalshi outcome (asks) + Poly inverse (from bids); sort on demand
            A = sorted(k.asks)                        # buy Kalshi YES ladder
            B = _inv(sorted(p.bids, reverse=True))    # buy Poly NO ladder
            s, pr, w = _sweep(A, B, self.max_cost)
            if s > 0:
                cands.append(("Kalshi YES", A[0][0], "Poly NO", B[0][0], s, pr, w))
        if g2:  # buy Kalshi inverse (from bids) + Poly outcome (asks)
            A = _inv(sorted(k.bids, reverse=True))    # buy Kalshi NO ladder
            B = sorted(p.asks)                        # buy Poly YES ladder
            s, pr, w = _sweep(A, B, self.max_cost)
            if s > 0:
                cands.append(("Kalshi NO", A[0][0], "Poly YES", B[0][0], s, pr, w))
        if not cands:
            return None
        leg1, a1, leg2, a2, sh, pr, worst = max(cands, key=lambda c: c[5])  # most profit
        label = (f"buy {leg1} @{a1:.3f} + buy {leg2} @{a2:.3f} = {a1 + a2:.3f} | "
                 f"{sh:.0f} shares, profit=${pr:.2f}, marginal_cost≤{worst:.3f}")
        return Opportunity("hedge", state.pair, round(pr, 3), round(sh), label)
