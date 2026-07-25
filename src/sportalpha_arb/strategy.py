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


def _depth(ladder, other_best, max_cost) -> float:
    """Hedgeable depth on one venue: total shares on `ladder` (buy ladder, price
    ASC) whose price, paired against the cheapest price on the OTHER venue, still
    costs < max_cost. A liquidity gauge — "how many shares does this side offer at
    prices that could still form a profitable hedge" — independent of the sweep."""
    if other_best is None:
        return 0.0
    tot = 0.0
    for price, size in ladder:
        if price + other_best >= max_cost:
            break            # ladder is sorted asc; no deeper level can qualify
        tot += size
    return tot


def _worst_price(ladder, qty) -> float:
    """Highest price level touched buying `qty` shares up `ladder` (price ASC) —
    i.e. the limit price this leg would need to fill `qty`."""
    if not ladder:
        return None
    rem = qty
    price = ladder[0][0]
    for pr, sz in ladder:
        price = pr
        rem -= sz
        if rem <= 1e-9:
            break
    return price


class HedgeArb:
    kind = "hedge"

    def __init__(self, max_cost: float = 0.95, kalshi_depth_multiple: float = 3.0,
                 min_shares: float = 50.0):
        self.max_cost = float(max_cost)
        # Execution plan: fire the SLOW leg (Poly) first; only once it fills do we
        # complete the hedge on the FAST leg (Kalshi). Fire only when the Kalshi
        # (second) leg shows at least this many times the trade size in hedgeable
        # depth, so the leg we race to complete — while already exposed on Poly —
        # reliably fills despite latency and book movement.
        self.kalshi_depth_multiple = float(kalshi_depth_multiple)
        # Absolute floor on the executable trade size — a ratio alone is meaningless
        # at tiny volume (3 sh vs 9 sh passes 3x but is pointless).
        self.min_shares = float(min_shares)

    def observe(self, state, now: float) -> None:
        pass

    def _combo(self, k_leg, K, p_leg, P):
        """Assess one combo. K = Kalshi buy ladder, P = Poly buy ladder, both
        price-ASC. Poly is the first leg (size = executable `sh`); Kalshi is the
        second. Returns a candidate tuple, or None if it fails the sweep or the
        Kalshi second-leg depth buffer."""
        sh, profit, worst = _sweep(K, P, self.max_cost)   # executable both-legs size
        if sh < self.min_shares:
            return None   # too small to bother (kills the "only a few shares" case)
        # Poly (first leg) already covers `sh` — it's part of the matched min.
        # Gate on the Kalshi (second/completion leg) hedgeable depth vs `sh`.
        k_depth = _depth(K, P[0][0] if P else None, self.max_cost)
        if k_depth < self.kalshi_depth_multiple * sh:
            return None
        ratio = k_depth / sh
        return (p_leg, P[0][0], _worst_price(P, sh), k_leg, K[0][0], _worst_price(K, sh),
                sh, profit, worst, k_depth, ratio)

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
            K = sorted(k.asks)                        # buy Kalshi YES ladder
            P = _inv(sorted(p.bids, reverse=True))    # buy Poly NO ladder
            c = self._combo("Kalshi YES", K, "Poly NO", P)
            if c:
                cands.append(c)
        if g2:  # buy Kalshi inverse (from bids) + Poly outcome (asks)
            K = _inv(sorted(k.bids, reverse=True))    # buy Kalshi NO ladder
            P = sorted(p.asks)                        # buy Poly YES ladder
            c = self._combo("Kalshi NO", K, "Poly YES", P)
            if c:
                cands.append(c)
        if not cands:
            return None
        (p_leg, p0, p_limit, k_leg, k0, k_limit,
         sh, pr, worst, k_depth, ratio) = max(cands, key=lambda c: c[6])  # most profit
        plan = {"poly_side": p_leg, "poly_price": p0, "poly_limit": p_limit,
                "kalshi_side": k_leg, "kalshi_shares": sh, "kalshi_limit": k_limit}
        label = (f"buy {p_leg} @{p0:.3f} [1st] + buy {k_leg} @{k0:.3f} [2nd] = {p0 + k0:.3f} | "
                 f"size={sh:.0f} sh, kalshi_depth={k_depth:.0f} sh ({ratio:.1f}x), "
                 f"profit=${pr:.2f}, marginal_cost≤{worst:.3f}")
        return Opportunity("hedge", state.pair, round(pr, 3), round(sh), label, plan=plan)
