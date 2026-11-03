#!/usr/bin/env python3
"""Filter 2 — soccer derivative fair-pricer, per venue, no external anchor.

For every upcoming soccer game on Kalshi and/or Polymarket US:
  1. take that venue's own main markets as truth: the 3-way result (mids,
     de-vigged) + ONE full-match total line (the most-traded one on Kalshi; on
     Poly, which has no volume in its snapshot, the two-sided line nearest 50/50);
  2. fit a Dixon-Coles goal model to them (rates l1, l2 and low-score correlation
     rho -> 3 numbers for 3 unknowns, so the main markets are matched exactly);
  3. price every derivative market the venue lists for that game from the model —
     totals at other lines, team totals, handicaps, BTTS, correct score, first to
     score, and the 1st / 2nd-half versions — and compare with the book.

Edge (per contract, after the taker fee):
  buy YES at ask      : fair - ask - fee
  buy NO  at 1 - bid  : bid - fair - fee
Fee per contract = coef * p * (1-p): Kalshi coef = 0.07 * series fee_multiplier,
Poly coef = the market's feeCoefficient (assumed same quadratic form). Kalshi rounds
the total fee UP to the cent, so tiny orders pay more than shown.

  python scripts/soccer_fair.py                          # both venues, next 48h, summary
  python scripts/soccer_fair.py --venue kalshi --hours 24 --min-edge 0.03
  python scripts/soccer_fair.py --game arsenal --all     # full table for matching games
  python scripts/soccer_fair.py --csv logs/fair.csv      # every priced market to CSV

READ THE EDGES AS "MODEL vs BOOK". The full-time numbers track the venues' own
market makers within ~1c (they price with similar models). Half-time markets
depend on --half (share of goals in the 1st half) and drift more, so a 2-4c 1H/2H
"edge" is as likely model error as mispricing until it is calibrated.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from sportalpha_arb import poly_rest  # noqa: E402
from sportalpha_arb.clients import (f2, init_kalshi, iso, kget, parse_ts,  # noqa: E402
                                    poly_client, quote_val)
from sportalpha_arb.soccer_model import HALF_DEFAULT, RHO_MAX, RHO_MIN, fit  # noqa: E402

PER_NAME = {"ft": "FT", "1h": "1H", "2h": "2H"}


@dataclass
class Quote:
    spec: tuple                 # model spec, see GoalModel.prob
    bid: float | None           # best bid / ask for YES on `spec`
    ask: float | None
    fee_coef: float
    market_id: str
    volume: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    inverted: bool = False      # YES on spec == the venue's SHORT/NO side


@dataclass
class Game:
    venue: str
    league: str
    title: str
    start: datetime
    codes: dict                 # {1: 'ARS', 2: 'HUL'}
    quotes: list = field(default_factory=list)
    game_id: str = ""


@dataclass
class Row:
    venue: str
    league: str
    game: str
    start: str
    period: str
    kind: str
    market: str
    fair: float
    fair_odds: float
    bid: float | None
    ask: float | None
    mid_minus_fair: float | None
    side: str
    cost: float | None
    edge: float | None
    ev_pct: float | None
    volume: float | None
    bid_size: float | None
    ask_size: float | None
    market_id: str


def _book(bid, ask, bsz=None, asz=None):
    """Normalize a YES book: drop empty sides (0 size / 0 or 1 price)."""
    if bid is not None and (bid <= 0 or (bsz is not None and bsz <= 0)):
        bid = None
    if ask is not None and (ask >= 1 or ask <= 0 or (asz is not None and asz <= 0)):
        ask = None
    return bid, ask


def label(spec: tuple, codes: dict) -> str:
    kind, per = spec[0], PER_NAME[spec[1]]
    t = lambda k: codes.get(k, str(k))  # noqa: E731
    if kind == "1x2":
        return f"{per} {'Draw' if spec[2] == 0 else t(spec[2]) + ' win'}"
    if kind == "total":
        return f"{per} Over {spec[2]:g}"
    if kind == "team_total":
        return f"{per} {t(spec[2])} over {spec[3]:g}"
    if kind == "spread":
        return f"{per} {t(spec[2])} win by >{spec[3]:g}"
    if kind == "btts":
        return f"{per} BTTS"
    if kind == "score":
        return f"{per} score {spec[2]}-{spec[3]}"
    if kind == "score_other":
        return f"{per} score other"
    if kind == "first":
        return f"{per} first goal: {'none' if spec[2] == 0 else t(spec[2])}"
    return str(spec)


def _close_score_other(quotes: list):
    """Turn ('score_other', per, None) placeholders into the complement of the
    exact scores the venue lists for that period."""
    for q in quotes:
        if q.spec[0] == "score_other":
            listed = frozenset((s.spec[2], s.spec[3]) for s in quotes
                               if s.spec[0] == "score" and s.spec[1] == q.spec[1])
            q.spec = ("score_other", q.spec[1], listed)


# --------------------------------------------------------------------------- Kalshi

def kalshi_games(now: datetime, args, log) -> list[Game]:
    fees = {s["ticker"]: 0.07 * (f2(s.get("fee_multiplier")) or 1.0)
            for s in kget("/series", "category=Sports").get("series") or []}
    horizon = now + timedelta(hours=args.hours)
    miles, cursor = [], ""
    while True:
        d = kget("/milestones", f"category=Sports&type=soccer_tournament_multi_leg"
                 f"&minimum_start_date={iso(now)}&limit=500" + (f"&cursor={cursor}" if cursor else ""))
        batch = d.get("milestones") or []
        miles += batch
        cursor = d.get("cursor")
        if not cursor or not batch or (parse_ts(batch[-1].get("start_date")) or horizon) > horizon:
            break
    miles = [m for m in miles
             if (parse_ts(m.get("start_date")) or horizon) <= horizon
             and (m.get("details") or {}).get("status", "not_started") == "not_started"
             and _league_ok(f"{(m.get('details') or {}).get('league', '')} {m.get('title', '')}", args)]
    series = sorted({t.split("-")[0] for m in miles for t in m.get("related_event_tickers") or []})
    log(f"  kalshi: {len(miles)} games in window, fetching {len(series)} series")
    events: dict = {}
    for s in series:
        cur = ""
        while True:
            try:
                d = kget("/events", f"series_ticker={s}&status=open&with_nested_markets=true&limit=200"
                         + (f"&cursor={cur}" if cur else ""))
            except Exception as e:   # noqa: BLE001
                log(f"    series {s} failed: {e}")
                break
            for e in d.get("events") or []:
                events[e["event_ticker"]] = e
            cur = d.get("cursor")
            if not cur:
                break

    games = []
    for ms in miles:
        det = ms.get("details") or {}
        main = det.get("main_game_event_ticker") or ""
        gev = events.get(main)
        mseries = main.split("-")[0]
        if not gev or not mseries.endswith("GAME"):
            continue
        prefix = mseries[:-4]
        codes, by_team = {}, {}
        for m in gev.get("markets") or []:
            code = m["ticker"].rsplit("-", 1)[1]
            if code in ("TIE", "DRAW"):
                continue
            by_team[(m.get("custom_strike") or {}).get("soccer_team")] = code
        c1, c2 = by_team.get(det.get("home_team_id")), by_team.get(det.get("away_team_id"))
        if not (c1 and c2):
            rest = main.split("-", 1)[1][7:]          # '26NOV05' + home code + away code
            cs = [c for c in by_team.values() if c]
            c1 = next((c for c in cs if rest.startswith(c)), None)
            c2 = next((c for c in cs if c != c1), None)
        if not (c1 and c2):
            continue
        codes = {1: c1, 2: c2}
        g = Game("kalshi", det.get("league") or prefix, gev.get("title") or main,
                 parse_ts(ms.get("start_date")), codes, game_id=main)
        team_of = {c1: 1, c2: 2}
        for t in ms.get("related_event_tickers") or []:
            ev = events.get(t)
            s = t.split("-")[0]
            if not ev or not s.startswith(prefix):
                continue
            kind = s[len(prefix):]
            per = "1h" if kind.startswith("1H") else "2h" if kind.startswith("2H") else "ft"
            base = kind[2:] if per != "ft" else kind
            fee = fees.get(s, 0.07)
            for m in ev.get("markets") or []:
                spec = _kalshi_spec(base, per, m, c1, c2, team_of)
                if spec is None:
                    continue
                bsz, asz = f2(m.get("yes_bid_size_fp")), f2(m.get("yes_ask_size_fp"))
                bid, ask = _book(f2(m.get("yes_bid_dollars")), f2(m.get("yes_ask_dollars")), bsz, asz)
                g.quotes.append(Quote(spec, bid, ask, fee, m["ticker"], f2(m.get("volume_fp")), bsz, asz))
        _close_score_other(g.quotes)
        games.append(g)
    return games


def _kalshi_spec(base, per, m, c1, c2, team_of):
    code = m["ticker"].rsplit("-", 1)[1]
    line = f2(m.get("floor_strike"))
    if base in ("GAME", ""):
        if code in ("TIE", "DRAW"):
            return ("1x2", per, 0)
        return ("1x2", per, team_of[code]) if code in team_of else None
    if base == "TOTAL" and line is not None and m.get("strike_type") == "greater":
        return ("total", per, line)
    if base in ("SPREAD", "TEAMTOTAL") and line is not None and m.get("strike_type") == "greater":
        team = team_of.get(re.sub(r"\d+$", "", code))
        if team:
            return ("spread" if base == "SPREAD" else "team_total", per, team, line)
        return None
    if base == "BTTS":
        return ("btts", per)
    if base == "SCORE":
        mm = re.fullmatch(rf"{re.escape(c1)}(\d+){re.escape(c2)}(\d+)", code)
        if mm:
            return ("score", per, int(mm.group(1)), int(mm.group(2)))
        if "other" in (m.get("yes_sub_title") or "").lower():
            return ("score_other", per, None)
    return None


# ----------------------------------------------------------------------------- Poly

def poly_games(cli, now: datetime, args, log) -> list[Game]:
    evs, off = [], 0
    while off < 3000:
        r = poly_rest.scall(lambda: cli.events.list({
            "active": True, "closed": False, "limit": 100, "offset": off, "tagSlug": "soccer",
            "startTimeMin": iso(now), "startTimeMax": iso(now + timedelta(hours=args.hours))}))
        batch = r.get("events", r) if isinstance(r, dict) else r
        if not batch:
            break
        evs += batch
        if len(batch) < 100:
            break
        off += 100
    evs = [e for e in evs if len(e.get("teams") or []) == 2 and not e.get("live")
           and (parse_ts(e.get("startTime")) or now) > now
           and ((e.get("marketCounts") or {}).get("numMarkets") or 0) > 3
           and _league_ok(f"{e['slug'].split('-')[0]} {e.get('title', '')}", args)]
    log(f"  poly: {len(evs)} games in window with derivative markets")
    games = []
    for e in evs:
        try:
            full = poly_rest.scall(lambda: cli.events.retrieve_by_slug(e["slug"]))
        except Exception as x:   # noqa: BLE001
            log(f"    {e['slug']} failed: {x}")
            continue
        full = full.get("event", full)
        g = _poly_game(full)
        if g:
            games.append(g)
    return games


def _poly_game(e: dict):
    slug = e["slug"]
    ab = [(t.get("abbreviation") or "").lower() for t in e.get("teams") or []]
    if len(ab) != 2 or not all(ab):
        return None
    if f"-{ab[1]}-{ab[0]}-" in slug and f"-{ab[0]}-{ab[1]}-" not in slug:
        ab.reverse()                  # team1 = first in the slug (exact-score i-j order)
    c1, c2 = ab
    team_of = {c1: 1, c2: 2}
    g = Game("poly", slug.split("-")[0], e.get("title") or slug, parse_ts(e.get("startTime")),
             {1: c1.upper(), 2: c2.upper()}, game_id=slug)
    for m in e.get("markets") or []:
        ms = m["slug"]
        i = ms.find(slug + "-")
        if i < 0:
            continue
        rest = ms[i + len(slug) + 1:]
        typ = m.get("sportsMarketTypeV2") or ""
        spec, invert = _poly_spec(rest, typ, m, team_of)
        if spec is None:
            continue
        bid, ask = _book(quote_val(m.get("bestBidQuote")), quote_val(m.get("bestAskQuote")))
        if invert:
            bid, ask = (1 - ask if ask is not None else None), (1 - bid if bid is not None else None)
        g.quotes.append(Quote(spec, bid, ask, f2(m.get("feeCoefficient")) or 0.0, ms, inverted=invert))
    _close_score_other(g.quotes)
    return g


def _poly_spec(rest: str, typ: str, m: dict, team_of: dict):
    """Market slug remainder (after the event slug) -> (spec, invert)."""
    per = "ft"
    tt = rest.startswith("ttg-")
    if tt:
        rest = rest[4:]
    if rest.startswith(("fh-", "sh-")):
        per, rest = ("1h" if rest[:2] == "fh" else "2h"), rest[3:]
    if tt:
        mm = re.fullmatch(r"([a-z0-9]+)-(\d+)pt5", rest)
        if mm and mm.group(1) in team_of:
            return ("team_total", per, team_of[mm.group(1)], int(mm.group(2)) + 0.5), False
        return None, False
    if typ == "SPORTS_MARKET_TYPE_SPREAD":
        line = f2(m.get("line"))
        longs = [s for s in m.get("marketSides") or [] if s.get("long")]
        team = team_of.get(((longs[0].get("team") or {}).get("abbreviation") or "").lower()) if longs else None
        if line is None or not team:
            return None, False
        if line < 0:                  # long = team -N  ->  P(team wins by > N)
            return ("spread", per, team, -line), False
        return ("spread", per, 3 - team, line), True   # long = team +N = NOT(opp wins by > N)
    if rest in team_of or rest == "draw":
        return ("1x2", per, team_of.get(rest, 0)), False
    mm = re.fullmatch(r"(\d+)pt5", rest)
    if mm and typ == "SPORTS_MARKET_TYPE_TOTAL":
        return ("total", per, int(mm.group(1)) + 0.5), False
    if rest == "btts":
        return ("btts", per), False
    mm = re.fullmatch(r"exact-score-(\d+)-(\d+)", rest)
    if mm:
        return ("score", per, int(mm.group(1)), int(mm.group(2))), False
    if rest == "exact-score-other":
        return ("score_other", per, None), False
    mm = re.fullmatch(r"ftts-([a-z0-9]+)", rest)
    if mm and (mm.group(1) in team_of or mm.group(1) == "none"):
        return ("first", per, team_of.get(mm.group(1), 0)), False
    return None, False


# ----------------------------------------------------------------------- fit + rows

def _league_ok(text: str, args) -> bool:
    return not args.league or any(x.lower() in text.lower() for x in args.league)


def _two_sided_mid(q: Quote, max_spread: float):
    if q.bid is None or q.ask is None or q.ask - q.bid > max_spread:
        return None
    return (q.bid + q.ask) / 2


def anchor_and_fit(g: Game, args):
    """-> (model, info str, anchor quote ids, poor_fit) or (None, reason, set(), True).

    The total anchor is the most-traded line among the "main" lines (two-sided,
    tight, mid within --anchor-band): extreme lines (O0.5 @ 95c, O5.5 @ 6c) often
    carry the volume but say little about the goal rate and lean on the model's tail
    shape, so they make poor anchors. Falls back to the line nearest 50/50."""
    res = {q.spec[2]: q for q in g.quotes if q.spec[0] == "1x2" and q.spec[1] == "ft"}
    mids = {k: _two_sided_mid(q, args.anchor_spread) for k, q in res.items()}
    if set(mids) != {0, 1, 2} or None in mids.values():
        return None, "no tight two-sided 3-way result", set(), True
    s = sum(mids.values())
    p1, px, p2 = mids[1] / s, mids[0] / s, mids[2] / s
    tots = [q for q in g.quotes if q.spec[0] == "total" and q.spec[1] == "ft"
            and _two_sided_mid(q, args.anchor_spread) is not None]
    if args.anchor_line is not None:
        tots = [q for q in tots if abs(q.spec[2] - args.anchor_line) < 1e-9]
    if not tots:
        return None, "no tight two-sided full-match total", set(), True
    lo, hi = args.anchor_band
    main = [q for q in tots if lo <= _two_sided_mid(q, 1) <= hi]
    if main:
        tq = min(main, key=lambda q: (-(q.volume or 0), abs(_two_sided_mid(q, 1) - 0.5), q.ask - q.bid))
    else:
        tq = min(tots, key=lambda q: (abs(_two_sided_mid(q, 1) - 0.5), q.ask - q.bid))
    p_over = _two_sided_mid(tq, 1)
    model = fit(p1, px, p2, tq.spec[2], p_over, half=args.half, rho=args.rho)
    vol = f" vol={tq.volume:.0f}" if tq.volume is not None else ""
    info = (f"anchor 1X2 {g.codes[1]}/X/{g.codes[2]} = {p1:.3f}/{px:.3f}/{p2:.3f} (mid sum {s:.3f}), "
            f"O{tq.spec[2]:g} = {p_over:.3f}{vol} | l1={model.l1:.2f} l2={model.l2:.2f} "
            f"rho={model.rho:+.3f} fit_rmse={model.rmse:.4f}")
    poor = model.rmse > args.max_rmse or not (RHO_MIN + 1e-3 < model.rho < RHO_MAX - 1e-3)
    if poor:
        info += "  ** POOR FIT (main markets not reproduced / rho at bound) — excluded from summary **"
    return model, info, {id(q) for q in res.values()} | {id(tq)}, poor


def rows_for(g: Game, model, anchors: set) -> list[Row]:
    rows = []
    for q in g.quotes:
        if id(q) in anchors:
            continue
        fair = model.prob(q.spec)
        if fair <= 0:
            continue
        fee = lambda p: q.fee_coef * p * (1 - p)  # noqa: E731
        cands = []
        if q.ask is not None:
            cands.append(("YES", q.ask, fair - q.ask - fee(q.ask)))
        if q.bid is not None:
            cands.append(("NO", 1 - q.bid, q.bid - fair - fee(q.bid)))
        side, cost, edge = max(cands, key=lambda c: c[2]) if cands else ("-", None, None)
        mid = (q.bid + q.ask) / 2 if (q.bid is not None and q.ask is not None) else None
        rows.append(Row(
            venue=g.venue, league=g.league, game=g.title, start=f"{g.start:%m-%d %H:%MZ}" if g.start else "",
            period=q.spec[1], kind=q.spec[0],
            market=label(q.spec, g.codes) + (" *" if q.inverted else ""), fair=fair, fair_odds=1 / fair,
            bid=q.bid, ask=q.ask, mid_minus_fair=(mid - fair) if mid is not None else None,
            side=side, cost=cost, edge=edge, ev_pct=(100 * edge / cost) if (edge is not None and cost) else None,
            volume=q.volume, bid_size=q.bid_size, ask_size=q.ask_size, market_id=q.market_id))
    return rows


_PERIODS = ["ft", "1h", "2h"]
_ORDER = {"1x2": 0, "total": 1, "team_total": 2, "spread": 3, "btts": 4, "first": 5, "score": 6, "score_other": 7}


def _fmt(x, w=6, d=3):
    return f"{x:{w}.{d}f}" if x is not None else " " * (w - 1) + "-"


def print_table(rows: list[Row], with_game: bool):
    hdr = f"   {'game':34} " if with_game else "   "
    print(hdr + f"{'market':26} {'fair':>6} {'odds':>6} {'bid':>6} {'ask':>6} {'mid-fv':>7} "
          f"{'side':>4} {'edge':>7} {'ev%':>6} {'vol':>7}")
    for r in rows:
        g = f"   {(r.venue[0].upper() + ' ' + r.game)[:34]:34} " if with_game else "   "
        odds = _fmt(r.fair_odds, 6, 2) if r.fair_odds < 1000 else "  >999"
        print(g + f"{r.market[:26]:26} {_fmt(r.fair)} {odds} {_fmt(r.bid, 6, 2)} "
              f"{_fmt(r.ask, 6, 2)} {_fmt(r.mid_minus_fair, 7)} {r.side:>4} {_fmt(r.edge, 7)} "
              f"{_fmt(r.ev_pct, 6, 1)} {_fmt(r.volume, 7, 0)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venue", choices=["kalshi", "poly", "both"], default="both")
    ap.add_argument("--hours", type=float, default=48, help="games kicking off within this (default 48)")
    ap.add_argument("--league", nargs="*", default=[],
                    help="substring filter on league / title (e.g. 'Europa' epl uel 'Serie A')")
    ap.add_argument("--game", nargs="*", default=[], help="print the full table for games whose title matches")
    ap.add_argument("--all", action="store_true", help="print the full table for every game")
    ap.add_argument("--min-edge", type=float, default=0.02, help="summary: edge after fees >= this (default 0.02)")
    ap.add_argument("--top", type=int, default=50, help="summary: show at most this many rows")
    ap.add_argument("--anchor-spread", type=float, default=0.05,
                    help="anchor markets must be two-sided with ask-bid <= this (default 0.05)")
    ap.add_argument("--anchor-line", type=float, default=None, help="force the anchor total line (e.g. 2.5)")
    ap.add_argument("--anchor-band", type=float, nargs=2, default=[0.30, 0.70], metavar=("LO", "HI"),
                    help="anchor total line must have its mid in [LO, HI] (default 0.30 0.70)")
    ap.add_argument("--half", type=float, default=HALF_DEFAULT, help="share of goals in the 1st half (default 0.45)")
    ap.add_argument("--rho", type=float, default=None, help="fix Dixon-Coles rho instead of fitting it")
    ap.add_argument("--max-rmse", type=float, default=0.002, help="flag fits worse than this")
    ap.add_argument("--include-poor", action="store_true", help="keep poor-fit games in the summary")
    ap.add_argument("--csv", help="write every priced market to this CSV")
    args = ap.parse_args()

    log = lambda *a: print(*a, file=sys.stderr)  # noqa: E731
    now = datetime.now(timezone.utc)
    games: list[Game] = []
    if args.venue in ("kalshi", "both"):
        init_kalshi()
        try:
            games += kalshi_games(now, args, log)
        except Exception as e:   # noqa: BLE001
            log(f"  kalshi failed: {e}")
    if args.venue in ("poly", "both"):
        try:
            games += poly_games(poly_client(), now, args, log)
        except Exception as e:   # noqa: BLE001
            log(f"  poly failed: {e}")
    games.sort(key=lambda g: (g.start or now, g.venue))

    all_rows: list[Row] = []
    summary_rows: list[Row] = []
    print(f"\n######## {now:%Y-%m-%d %H:%M:%SZ}  {len(games)} game(s), next {args.hours:g}h")
    for g in games:
        model, info, anchors, poor = anchor_and_fit(g, args)
        n_deriv = len(g.quotes) - len(anchors)
        head = (f"\n== {g.venue.upper():6} {g.start:%m-%d %H:%MZ}  {g.league[:22]:22} {g.title}"
                f"  [{g.codes[1]} v {g.codes[2]}]  {n_deriv} derivative mkts")
        show = args.all or any(x.lower() in g.title.lower() for x in args.game)
        if model is None:
            print(head + f"\n   skip: {info}")
            continue
        rows = rows_for(g, model, anchors)
        all_rows += rows
        if not poor or args.include_poor:
            summary_rows += rows
        print(head + f"\n   {info}")
        if show:
            rows.sort(key=lambda r: (_PERIODS.index(r.period), _ORDER.get(r.kind, 9), r.market))
            print_table(rows, with_game=False)

    hits = sorted((r for r in summary_rows if r.edge is not None and r.edge >= args.min_edge),
                  key=lambda r: -r.edge)
    print(f"\n######## {len(hits)} market(s) with edge >= {args.min_edge:.3f} after fees "
          f"(of {len(all_rows)} priced){'' if len(hits) <= args.top else f'; top {args.top}'}")
    if hits:
        print_table(hits[:args.top], with_game=True)
    print("\n   fair = model P(YES); odds = 1/fair (decimal); mid-fv = book mid - fair; "
          "edge = per-contract profit after taker fee on the better side;\n"
          "   '*' = Poly short side quoted as YES.  1H/2H rows depend on --half — treat as unverified.")
    if args.csv and all_rows:
        with open(args.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(asdict(all_rows[0]).keys()))
            w.writeheader()
            for r in all_rows:
                w.writerow(asdict(r))
        log(f"  wrote {len(all_rows)} rows -> {args.csv}")


if __name__ == "__main__":
    main()
