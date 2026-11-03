"""Dixon-Coles goal model: fit a game's goal rates to its main markets, then price
every derivative market (totals, team totals, handicaps, BTTS, correct score,
first-to-score, 1st/2nd half versions) from the same score distribution.

Model. Team goals are Poisson(l1), Poisson(l2). Plain independent Poisson is known
to under-price draws / low scores, so the four low-score cells get the Dixon-Coles
correction tau(i,j) with a correlation parameter rho (rho < 0 => more 0-0 / 1-1).
The correction keeps total probability at 1.

Fit. Inputs are the venue's own most-traded markets: the 3-way result (home, draw,
away -> 2 independent numbers) and one full-match total line (P(over L)). That is 3
numbers for 3 unknowns (l1, l2, rho), so the main markets are normally reproduced
exactly; `rmse` > ~0.005 means they could not be (rho hit its bound) and the
derived prices are less trustworthy.

Halves. The 1st half is modelled as the same process with rates l*half, the 2nd
with l*(1-half). `half` ~0.45 (empirically ~44-46% of goals fall in the 1st half).

Pure Python (no numpy): grids are 11x11, the fit is a tiny Nelder-Mead.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

MAXG = 10                 # score grid 0..MAXG per team (mass beyond is negligible)
RHO_MIN, RHO_MAX = -0.25, 0.15
HALF_DEFAULT = 0.45


def _pois(lam: float) -> list[float]:
    p = [math.exp(-lam)]
    for k in range(1, MAXG + 1):
        p.append(p[-1] * lam / k)
    return p


def rho_range(l1: float, l2: float) -> tuple[float, float]:
    """rho keeping every tau >= 0, intersected with a sane practical band."""
    lo = max(RHO_MIN, -1.0 / l1, -1.0 / l2)
    hi = min(RHO_MAX, 1.0 / (l1 * l2))
    return lo, hi


def dc_grid(l1: float, l2: float, rho: float) -> list[list[float]]:
    """P(team1 = i, team2 = j) for i, j in 0..MAXG."""
    a, b = _pois(l1), _pois(l2)
    g = [[a[i] * b[j] for j in range(MAXG + 1)] for i in range(MAXG + 1)]
    g[0][0] *= 1 - l1 * l2 * rho
    g[0][1] *= 1 + l1 * rho
    g[1][0] *= 1 + l2 * rho
    g[1][1] *= 1 - rho
    return g


def _result(g) -> tuple[float, float, float]:
    w1 = d = w2 = 0.0
    for i, row in enumerate(g):
        for j, p in enumerate(row):
            if i > j:
                w1 += p
            elif i == j:
                d += p
            else:
                w2 += p
    return w1, d, w2


def _over(g, line: float) -> float:
    return sum(p for i, row in enumerate(g) for j, p in enumerate(row) if i + j > line)


@dataclass
class GoalModel:
    l1: float
    l2: float
    rho: float
    half: float = HALF_DEFAULT
    rmse: float = 0.0
    _grids: dict = field(default_factory=dict, repr=False)

    def rates(self, period: str) -> tuple[float, float]:
        f = {"ft": 1.0, "1h": self.half, "2h": 1.0 - self.half}[period]
        return self.l1 * f, self.l2 * f

    def grid(self, period: str):
        if period not in self._grids:
            a, b = self.rates(period)
            lo, hi = rho_range(a, b)
            self._grids[period] = dc_grid(a, b, min(max(self.rho, lo), hi))
        return self._grids[period]

    def prob(self, spec: tuple) -> float:
        """P(spec). Spec kinds (team is 1 or 2; period 'ft' / '1h' / '2h'):
          ('1x2', per, out)              out: 1, 2, or 0 (= draw)
          ('total', per, line)           total goals > line
          ('team_total', per, team, line)
          ('spread', per, team, n)       team wins by more than n
          ('btts', per)
          ('score', per, i, j)           exact score team1 i - team2 j
          ('score_other', per, listed)   score NOT in the frozenset `listed`
          ('first', per, team)           team scores first in period; 0 = no goal
        """
        kind, per = spec[0], spec[1]
        g = self.grid(per)
        cells = ((i, j, p) for i, row in enumerate(g) for j, p in enumerate(row))
        if kind == "1x2":
            w1, d, w2 = _result(g)
            return {1: w1, 0: d, 2: w2}[spec[2]]
        if kind == "total":
            return _over(g, spec[2])
        if kind == "team_total":
            team, line = spec[2], spec[3]
            return sum(p for i, j, p in cells if (i if team == 1 else j) > line)
        if kind == "spread":
            team, n = spec[2], spec[3]
            return sum(p for i, j, p in cells if ((i - j) if team == 1 else (j - i)) > n)
        if kind == "btts":
            return sum(p for i, j, p in cells if i > 0 and j > 0)
        if kind == "score":
            i, j = spec[2], spec[3]
            return g[i][j] if i <= MAXG and j <= MAXG else 0.0
        if kind == "score_other":
            return 1.0 - sum(g[i][j] for i, j in spec[2] if i <= MAXG and j <= MAXG)
        if kind == "first":
            p0 = g[0][0]
            if spec[2] == 0:
                return p0
            a, b = self.rates(per)
            return (a if spec[2] == 1 else b) / (a + b) * (1 - p0)
        raise ValueError(f"unknown spec {spec!r}")


def _nelder_mead(f, x0, step=0.25, iters=600, tol=1e-14):
    n = len(x0)
    pts = [list(x0)] + [[x0[j] + (step if j == i else 0.0) for j in range(n)] for i in range(n)]
    vals = [f(p) for p in pts]
    for _ in range(iters):
        order = sorted(range(n + 1), key=vals.__getitem__)
        pts, vals = [pts[i] for i in order], [vals[i] for i in order]
        if vals[-1] - vals[0] < tol:
            break
        c = [sum(p[j] for p in pts[:-1]) / n for j in range(n)]
        xr = [c[j] + (c[j] - pts[-1][j]) for j in range(n)]
        fr = f(xr)
        if fr < vals[0]:
            xe = [c[j] + 2 * (c[j] - pts[-1][j]) for j in range(n)]
            fe = f(xe)
            pts[-1], vals[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = xr, fr
        else:
            xc = [c[j] + 0.5 * (pts[-1][j] - c[j]) for j in range(n)]
            fc = f(xc)
            if fc < vals[-1]:
                pts[-1], vals[-1] = xc, fc
            else:
                pts = [pts[0]] + [[pts[0][j] + 0.5 * (p[j] - pts[0][j]) for j in range(n)]
                                  for p in pts[1:]]
                vals = [vals[0]] + [f(p) for p in pts[1:]]
    i = min(range(n + 1), key=vals.__getitem__)
    return pts[i], vals[i]


def _total_mean(line: float, p_over: float) -> float:
    """Poisson mean mu with P(N > line) = p_over (bisection) — a starting point."""
    lo, hi = 0.05, 10.0
    for _ in range(60):
        mu = (lo + hi) / 2
        p = 1 - sum(_pois(mu)[k] for k in range(int(math.floor(line)) + 1))
        lo, hi = (mu, hi) if p < p_over else (lo, mu)
    return (lo + hi) / 2


def fit(p1: float, px: float, p2: float, line: float, p_over: float,
        half: float = HALF_DEFAULT, rho: float | None = None) -> GoalModel:
    """Fit (l1, l2, rho) so the model reproduces P(team1 win), P(draw), P(team2 win)
    (already de-vigged, summing to 1) and P(total > line). `rho=None` fits rho
    freely within its bounds; a number fixes it."""
    def unpack(x):
        l1, l2 = math.exp(x[0]), math.exp(x[1])
        r = x[2] if rho is None else rho
        lo, hi = rho_range(l1, l2)
        rc = min(max(r, lo), hi)
        return l1, l2, rc, (r - rc) ** 2

    def obj(x):
        l1, l2, r, pen = unpack(x)
        g = dc_grid(l1, l2, r)
        a, d, b = _result(g)
        return (a - p1) ** 2 + (d - px) ** 2 + (b - p2) ** 2 + (_over(g, line) - p_over) ** 2 + pen

    mu = _total_mean(line, p_over)
    share = min(max(0.5 + 0.6 * (p1 - p2), 0.1), 0.9)
    x0 = [math.log(mu * share), math.log(mu * (1 - share)), -0.05 if rho is None else rho]
    x, v = _nelder_mead(obj, x0)
    x, v = _nelder_mead(obj, x)            # restart once: cheap insurance against stalls
    l1, l2, r, _ = unpack(x)
    return GoalModel(l1, l2, r, half=half, rmse=math.sqrt(max(v, 0.0) / 4))
