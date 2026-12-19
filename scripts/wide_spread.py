#!/usr/bin/env python3
"""Filter: upcoming game markets in the chosen leagues with a wide or empty book.

  1. Keep markets whose YES book has ask - bid >= --min-spread (default 0.15),
     ignoring fractional dust levels < --min-level-size (default 1.0).
     A missing bid counts as 1c and a missing ask as 99c.
  2. Keep only events --min-hours .. --max-hours away (default 24h .. 30 days).
       Kalshi  occurrence_datetime (≈ the event's expected end; close_time can be
               days later, so it is not used)
       Poly    gameStartTime; futures and markets without one use endDate
  3. Keep only markets that have traded (with optional --min-volume floor) and
     have sane (non-lopsided) pricing:
       - total volume > 0 (and >= --min-volume, default 0) and a last trade price
       - last price in [--min-price, --max-price] (default 0.10 .. 0.90),
         bid <= max_price - 0.05, ask >= min_price + 0.10
       - drop dead underdogs (bid <= 0.05 and ask <= 0.35) and stale/dumped
         books where ask is >= --max-last-drop (default 0.15) below last trade
       Kalshi  volume_fp + last_price_dollars (from the market list)
       Poly    websocket snapshot of each candidate (live book + stats)
  4. Group the markets by game and write one row per game to
     logs/wide_spread-<time>.csv (per venue, largest total volume first):
     league, game, event time, how many markets qualify, their total volume,
     and in the last column every qualifying market's key (Kalshi ticker / Poly
     slug), one per line. The terminal only shows progress and the counts.
       Kalshi  a game's markets sit in several series (winner, total, corners, ...)
               whose event tickers share a suffix (KXFACUPGAME-26DEC05MUNCOV,
               KXFACUPADVANCE-26DEC05MUNCOV); that suffix is the game
       Poly    league + teams + date from the slug (atc-lg1-tou-psg-2026-12-04-tou
               -> lg1-tou-psg-2026-12-04, also the game event's slug)
  5. Dedup: drop markets whose key already appears in any earlier
     logs/wide_spread-*.csv; a game is written only if it has at least one new
     market, and its row lists only the new ones. Nothing new = no CSV.
     --no-dedup turns it off.

  python scripts/wide_spread.py                          # sports, both venues
  python scripts/wide_spread.py --min-spread 0.20        # stricter spread floor
  python scripts/wide_spread.py --kalshi-categories       # Kalshi: all categories

Sports: --sports picks the sport (exact name, case-insensitive; default Soccer
Basketball Football Motorsport; the flag alone = every sport). Kalshi: the
series tag (Soccer, Basketball, Football = American, Motorsport, ...). Poly:
eventSubcategory (SOCCER, BASKETBALL, FOOTBALL = American, MOTORSPORT, ...).

Leagues (soccer, basketball and football; motorsport is not filtered): the
LEAGUES whitelist below, by Kalshi event `product_metadata.competition` and by
the Poly slug's league code (e.g. "epl" in asc-epl-...). Women's editions of
the listed competitions count too. US college sports keep Division I (FBS/FCS
for football, D1 men's/women's for basketball and soccer) and drop D2/D3.
--all-leagues turns it off.

Result markets only. Soccer / basketball / football: the full-game win/draw/loss
(1X2 / moneyline) markets only; no to-advance, spreads, totals, halves or props.
  Kalshi  competition_scope "Game" (winner series, excluding *ADVANCE / advance
          markets) or "Regulation Time Moneyline" (cup 1X2)
  Poly    sportsMarketType soccer_team_full_time_winner,
          basketball_team_full_game_winner, football_team_full_game_winner
All advance / to-advance markets are excluded across every sport.
Motorsport: race markets (not season-long): Kalshi competition_scope not a
futures-type scope; Poly types every F1 race market as a future, so a race date
in the slug (tec-f1-eaadgp-2026-12-06-...) decides. --include-futures turns all
of this off.

Categories: sports by default; pass names (substring match, case-insensitive),
or the flag with no names for all:
  Kalshi  event `category` (Sports, Entertainment, Science and Technology, ...)
  Poly    market `category` (sports, culture, technology, science, ...). The
          terminal lists every category seen in the scan.

Read-only: no orders.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from sportalpha_arb.clients import (clean_book, f2, init_kalshi, kget,  # noqa: E402
                                    parse_ts, poly_client, quote_val)
from sportalpha_arb.exec_types import sibling_bounds  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

KALSHI_CATS = ["Sports"]
POLY_CATS = ["sports"]
SPORTS = ["Soccer", "Basketball", "Football"]

# Mainstream leagues with verified ESPN probability anchors (DraftKings odds and/or ESPN Predictor).
# (league, Kalshi competition names, Poly slug codes). Kalshi names are matched
# case-insensitively with any women's marker ("(W)", "Women", "Women's") removed.
LEAGUES = [
    # top five European soccer leagues
    ("Premier League", ["EPL"], ["epl"]),
    ("La Liga", ["La Liga"], ["lal"]),
    ("Serie A", ["Serie A"], ["sea"]),
    ("Bundesliga", ["Bundesliga"], ["bun"]),
    ("Ligue 1", ["Ligue 1"], ["lg1"]),
    # European club competitions
    ("Champions League", ["Champions League"], ["ucl"]),
    ("Champions League (W)", [], ["uwcl"]),
    ("Europa League", ["Europa League"], ["uel"]),
    ("Conference League", ["Conference League"], ["uecl"]),
    # major international competitions
    ("World Cup", ["FIFA World Cup", "FIFA World Cup Qualifiers"], ["fwc"]),
    ("Euros", ["Euros", "European Championship"], []),
    ("UEFA Nations League", ["UEFA Nations League"], ["unl"]),
    ("Copa America", ["Copa America"], []),
    ("AFCON", ["AFCON"], ["afcq"]),
    ("Gold Cup", ["CONCACAF Gold Cup"], []),
    ("CONCACAF Nations League", ["CONCACAF Nations League"], ["cnl"]),
    # Americas soccer
    ("MLS", ["MLS"], ["mls"]),
    ("Brasileirao", ["Brasileiro Serie A"], ["bra"]),
    ("Liga MX", ["Liga MX", "Liga MX Apertura"], ["lmx"]),
    ("Argentina Primera", ["Argentina Primera Division"], ["lpa"]),
    # mainstream women's soccer leagues with ESPN DraftKings odds
    ("WSL", ["WSL", "Women's Super League"], ["wsl"]),
    ("Liga F", ["Liga F", "Spanish Liga F"], ["ligaf"]),
    ("NWSL", ["NWSL"], ["nwsl"]),
    # basketball (pro + NCAA Division I)
    ("NBA", ["Pro Basketball (M)"], ["nba"]),
    ("WNBA", ["Pro Basketball (W)"], ["wnba"]),
    ("NCAA Basketball", ["NCAA Basketball (M)"], ["cbb"]),
    ("NCAA Basketball (W)", ["NCAA Basketball (W)"], ["wcbb"]),
    # football (pro + NCAA Division I: FBS + FCS)
    ("NFL", ["Pro Football"], ["nfl"]),
    ("NCAA Football", ["NCAA Football"], ["cfb"]),
]
LEAGUE_SPORTS = {"soccer", "basketball", "football"}   # sports the league whitelist applies to

# Kalshi competition_scope values that are not about one game
NON_GAME_SCOPES = {s.lower() for s in [
    "Future", "Awards", "Award Specials", "Award Finalists", "Monthly Awards", "Next Club",
    "Next Team", "Next Manager", "Managers", "Coaches", "Relegation", "Promotion", "Trophies",
    "League Leader", "League Leaders", "Standings", "Season Stats", "Season Specials",
    "Season Averages", "Trebles", "Rivalries", "Team Points", "Sanctions", "Player Goals",
    "Retirement", "Host", "Stat Leaders", "Early-Season Tournaments", "KenPom",
    "AP Poll", "AP Poll Futures", "Tournament Seeds", "Tournament Specials",
    "Conference Champion", "Win Totals", "H2H Win Total", "Championship Qualifiers",
    "Reg Season Futures", "Franchise Expansion", "Player Transactions", "Playoff Hosts",
    "Playoff Seeds", "Winner Specials", "Draft", "All-Star Weekend", "Streaks", "Divisions",
    "Hall of Fame", "Mid-Season Cup", "Cup Futures"]}


@dataclass
class Row:
    venue: str
    category: str
    sub: str
    title: str
    key: str                          # Kalshi market ticker / Poly market slug
    bid: float | None
    ask: float | None
    bid_size: float | None = None
    ask_size: float | None = None
    last: float | None = None         # last traded price
    volume_24h: float | None = None   # Kalshi only (Poly has no 24h figure)
    volume_total: float | None = None  # contracts / shares traded since listing
    open_interest: float | None = None
    last_trade_time: datetime | None = None   # Poly only
    close: datetime | None = None
    event_time: datetime | None = None   # event time (Kalshi ≈ expected end) / futures end
    league: str = ""
    game: str = ""                    # game title
    game_key: str = ""                # Kalshi event-ticker suffix / Poly event slug
    siblings: tuple[str, ...] = ()    # mutually exclusive sibling market keys in same game
    yes_team: str = ""                # YES outcome team name (empty for draw)
    no_team: str = ""                 # opponent / NO outcome team name
    yes_abbr: str = ""                # YES outcome team abbreviation
    no_abbr: str = ""                 # opponent team abbreviation
    is_draw: bool = False             # True for soccer draw/tie market
    is_two_way_split: bool = False    # True on Kalshi 2-market game (2 separate YES tickers)

    @property
    def spread(self) -> float | None:
        return None if self.bid is None or self.ask is None else self.ask - self.bid


class Progress:
    """One self-updating stderr line: count, and with a known total also % and ETA."""

    def __init__(self, label: str, total: int | None = None):
        self.label, self.total, self.t0 = label, total, time.monotonic()
        self.tty = sys.stderr.isatty()
        self._last = 0.0

    def update(self, n: int, extra: str = ""):
        now = time.monotonic()
        if now - self._last < 0.2 and (self.total is None or n < self.total):
            return
        self._last = now
        el = now - self.t0
        if self.total:
            eta = el / n * (self.total - n) if n else 0
            msg = f"{n}/{self.total} ({n / self.total:.0%})  {_dur(el)} elapsed, ~{_dur(eta)} left"
        else:
            msg = f"{n}  {_dur(el)} elapsed"
        line = f"  {self.label}: {msg}{'  ' + extra if extra else ''}"
        if self.tty:
            sys.stderr.write("\r\033[K" + line)
            sys.stderr.flush()
        elif now - getattr(self, "_last_plain", 0) >= 15:     # piped: a line every 15 s
            self._last_plain = now
            print(line, file=sys.stderr)

    def done(self):
        if self.tty:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()


def _dur(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def _hours_to(t: datetime | None, now: datetime) -> float | None:
    return None if t is None else (t - now).total_seconds() / 3600


def _in_window(t: datetime | None, now: datetime, args) -> bool:
    """Event between --min-hours and --max-hours from now (no time known: excluded)."""
    h = _hours_to(t, now)
    return h is not None and h >= args.min_hours and (not args.max_hours or h <= args.max_hours)


def _cat_ok(cat: str, wanted: list[str]) -> bool:
    """No categories given = all."""
    if not wanted:
        return True
    c = (cat or "").lower()
    return any(w.lower() in c for w in wanted)


_WOMEN = ("(w)", "women's", "womens", "women")


def _base_comp(name: str) -> str:
    n = " ".join((name or "").lower().split())
    for w in _WOMEN:
        n = n.replace(w, " ")
    return " ".join(n.split())


_WOMEN_ONLY = {
    "WNBA", "Liga F", "WSL", "NWSL", "NCAA Basketball (W)", "Champions League (W)",
}
_KALSHI_LOWER_DIV = re.compile(r"D(?:2|3|II|III)GAME$", re.I)
_KALSHI_LEAGUE = {_base_comp(k): lg for lg, ks, _ in LEAGUES for k in ks}
_POLY_LEAGUE = {c: lg for lg, _, cs in LEAGUES for c in cs}
_WOMEN_COMP_RE = re.compile(r"\b(?:women'?s?|femenil|frauen)\b|\(w\)", re.I)


def _kalshi_league(ev: dict) -> str | None:
    """Whitelisted league name (only verified ESPN-anchored leagues), or None."""
    if _KALSHI_LOWER_DIV.search(ev.get("series_ticker") or ""):
        return None
    comp = (ev.get("product_metadata") or {}).get("competition") or ""
    lg = _KALSHI_LEAGUE.get(_base_comp(comp))
    if not lg:
        return None
    # Drop women's editions of non-women-only competitions (e.g. Liga MX Femenil, Serie A Women)
    # unless explicitly listed as a women's anchored league in LEAGUES.
    if lg not in _WOMEN_ONLY and _WOMEN_COMP_RE.search(comp):
        return None
    return lg


# Soccer / basketball / football: only the full-game result markets (no
# to-advance). Kalshi scope "Game" covers winner series (KXEPLGAME,
# KXNCAAMBGAME, KXNCAAFGAME, ...) as well as *ADVANCE series, so advance
# markets are explicitly excluded across all sports; cups list the 90-minute
# 1X2 as "Regulation Time Moneyline".
RESULT_SCOPES = {"game", "regulation time moneyline"}
RESULT_POLY_TYPES = {"soccer_team_full_time_winner",
                     "basketball_team_full_game_winner",
                     "football_team_full_game_winner"}

_ADVANCE_TEXT = re.compile(r"\badvanc(?:e|es|ing)\b|\bto\s+advance\b|stage\s+advanced", re.I)


def _kalshi_is_advance(ev: dict, series_title: str = "", m: dict | None = None) -> bool:
    """True for any to-advance / advance-related Kalshi event or market."""
    scope = (ev.get("product_metadata") or {}).get("competition_scope") or ""
    for code in (ev.get("series_ticker"), ev.get("event_ticker"), scope,
                 m.get("ticker") if m else None):
        if code and "advance" in code.lower():
            return True
    for text in (series_title, ev.get("title"), ev.get("sub_title"),
                 m.get("title") if m else None, m.get("yes_sub_title") if m else None):
        if text and _ADVANCE_TEXT.search(text):
            return True
    return False


def _poly_is_advance(m: dict) -> bool:
    """True for any to-advance / advance-related Poly market."""
    for code in (m.get("sportsMarketType"), m.get("sportsMarketTypeV2"), m.get("slug")):
        if code and "advance" in code.lower():
            return True
    for text in (m.get("question"), m.get("titleShort"), m.get("title")):
        if text and _ADVANCE_TEXT.search(text):
            return True
    return False


def _kalshi_is_game(ev: dict, sport: str, series_title: str = "") -> bool:
    if _kalshi_is_advance(ev, series_title):
        return False
    scope = ((ev.get("product_metadata") or {}).get("competition_scope") or "").strip().lower()
    if sport.lower() in LEAGUE_SPORTS:
        return scope in RESULT_SCOPES
    return bool(scope) and scope not in NON_GAME_SCOPES


_SLUG_DATE = re.compile(r"-\d{4}-\d{2}-\d{2}(-|$)")


def _poly_is_game(m: dict, sport: str) -> bool:
    if _poly_is_advance(m):
        return False
    if sport.lower() == "motorsport":     # race markets are typed FUTURE too
        return bool(_SLUG_DATE.search(m["slug"]))
    if sport.lower() in LEAGUE_SPORTS:
        return (m.get("sportsMarketType") or "").lower() in RESULT_POLY_TYPES
    return not (m.get("sportsMarketTypeV2") == "SPORTS_MARKET_TYPE_FUTURE"
                or (m.get("marketType") or "").lower() == "futures")


def _sport_ok(sub: str, wanted: list[str]) -> bool:
    """Exact sport name (case-insensitive); no names given = all."""
    return not wanted or (sub or "").lower() in {w.lower() for w in wanted}


def _match_sport(series_tags: list[str], wanted: list[str]) -> str | None:
    """Return the first matching sport tag (case-insensitive), or None."""
    if not wanted:
        return series_tags[0] if series_tags else "-"
    want = {w.lower() for w in wanted}
    for t in series_tags:
        if t.lower() in want:
            return t
    return None


def _qualifies(bid, ask, args, syn_bid=None, syn_ask=None) -> bool:
    """ask - bid >= --min-spread, a missing bid counting as 1c and a missing ask
    as 99c (so a market with only a 5c ask is not wide). Sibling bounds further
    tighten the effective spread using mutually exclusive outcomes in the game."""
    b = 0.01 if bid is None else bid
    a = 0.99 if ask is None else ask
    if syn_bid is not None:
        b = max(b, syn_bid)
    if syn_ask is not None:
        a = min(a, syn_ask)
    return a - b >= args.min_spread - 1e-9


def _price_ok(bid: float | None, ask: float | None, last: float | None, args) -> bool:
    """Reject lopsided odds, dead underdogs, and stale/dumped books."""
    if last is None:
        return False
    if not (args.min_price - 1e-9 <= last <= args.max_price + 1e-9):
        return False
    if bid is not None and bid > args.max_price - 0.05 + 1e-9:
        return False
    if ask is not None and ask < args.min_price + 0.10 - 1e-9:
        return False
    if (bid is None or bid <= 0.05 + 1e-9) and ask is not None and ask <= 0.35 + 1e-9:
        return False
    if ask is not None and args.max_last_drop > 0 and last - ask >= args.max_last_drop - 1e-9:
        return False
    return True


def _cats(seen: dict) -> str:
    return ", ".join(f"{c}={n}" for c, n in sorted(seen.items(), key=lambda kv: -kv[1]))


# --------------------------------------------------------------------------- Kalshi

def kalshi_rows(args, log) -> list[Row]:
    now = datetime.now(timezone.utc)
    tags: dict[str, list[str]] = {}
    series_titles: dict[str, str] = {}
    for s in kget("/series").get("series") or []:
        tags[s["ticker"]] = [t for t in (s.get("tags") or []) if t]
        series_titles[s["ticker"]] = s.get("title") or ""
    rows, seen_cats, n_mkts, n_wide, n_window, n_traded, cursor, pages = [], {}, 0, 0, 0, 0, "", 0
    prog = Progress("kalshi: event pages")
    while pages < args.kalshi_max_pages:
        d = kget("/events", "status=open&with_nested_markets=true&limit=200"
                 + (f"&cursor={quote(cursor, safe='')}" if cursor else ""))
        pages += 1
        for ev in d.get("events") or []:
            cat = ev.get("category") or "-"
            if not _cat_ok(cat, args.kalshi_categories):
                continue
            st = ev.get("series_ticker") or ""
            sport = _match_sport(tags.get(st, []), args.sports)
            if sport is None:
                continue
            whitelisted = _kalshi_league(ev)
            league = whitelisted or (ev.get("product_metadata") or {}).get("competition") or "-"
            if sport.lower() in LEAGUE_SPORTS and not args.all_leagues and not whitelisted:
                continue
            stitle = series_titles.get(st, "")
            if _kalshi_is_advance(ev, stitle):
                continue
            if not args.include_futures and not _kalshi_is_game(ev, sport, stitle):
                continue
            ev_mkts = [m for m in (ev.get("markets") or [])
                       if m.get("status") in (None, "active", "open")
                       and not _kalshi_is_advance(ev, stitle, m)]
            ev_books = {}
            for m in ev_mkts:
                bsz_m, asz_m = f2(m.get("yes_bid_size_fp")), f2(m.get("yes_ask_size_fp"))
                ev_books[m["ticker"]] = (
                    clean_book(f2(m.get("yes_bid_dollars")), f2(m.get("yes_ask_dollars")), bsz_m, asz_m),
                    bsz_m, asz_m,
                )
            for m in ev_mkts:
                n_mkts += 1
                seen_cats[league] = seen_cats.get(league, 0) + 1
                tk = m["ticker"]
                (bid, ask), bsz, asz = ev_books[tk]
                sib_keys = tuple(k for k in ev_books if k != tk)
                syn_bid, syn_ask = sibling_bounds([ev_books[k][0] for k in sib_keys], complete=True)
                if not _qualifies(bid, ask, args, syn_bid=syn_bid, syn_ask=syn_ask):
                    continue
                n_wide += 1
                # occurrence_datetime ≈ the event's expected end; close_time can be days later
                event_time = parse_ts(m.get("occurrence_datetime")) or parse_ts(m.get("expected_expiration_time"))
                if not _in_window(event_time, now, args):
                    continue
                n_window += 1
                vol = f2(m.get("volume_fp")) or 0.0
                last = f2(m.get("last_price_dollars")) or None
                allow_untraded = bool(getattr(args, "allow_untraded", False))
                if not allow_untraded:
                    if vol <= 0:
                        continue
                    n_traded += 1
                    eff_ask_check = min(ask, syn_ask) if (ask is not None and syn_ask is not None) else (syn_ask if ask is None else ask)
                    if vol < args.min_volume or not _price_ok(bid, eff_ask_check, last, args):
                        continue
                elif vol > 0:
                    n_traded += 1
                label = (m.get("yes_sub_title") or m.get("title") or "").strip()
                title = ev.get("title") or ev.get("event_ticker")
                ev_title = ev.get("title") or ""
                game_title = ev_title.split(":")[0].strip() or ev_title
                suffix = tk.rsplit("-", 1)[-1]
                is_draw = (label.lower() in ("tie", "draw") or suffix.upper() in ("TIE", "DRAW"))
                yes_team = "" if is_draw else label
                yes_abbr = "" if is_draw else suffix
                is_two_way_split = (sport.lower() in ("basketball", "football") and len(ev_mkts) == 2)
                rows.append(Row(
                    "kalshi", cat, sport,
                    f"{title} | {label}" if label and label != title else title,
                    tk, bid, ask,
                    bsz if bid is not None else None,
                    asz if ask is not None else None,
                    last=last,
                    volume_24h=f2(m.get("volume_24h_fp")), volume_total=vol,
                    open_interest=f2(m.get("open_interest_fp")), close=parse_ts(m.get("close_time")),
                    event_time=event_time, league=league,
                    game=game_title,
                    game_key=(ev.get("event_ticker") or tk).split("-", 1)[-1],
                    siblings=sib_keys,
                    yes_team=yes_team,
                    yes_abbr=yes_abbr,
                    is_draw=is_draw,
                    is_two_way_split=is_two_way_split))
        prog.update(pages, f"{n_mkts} markets, {n_wide} wide or empty, {n_window} in window, "
                           f"{len(rows)} qualified")
        cursor = d.get("cursor")
        if not cursor:
            break
    prog.done()
    log(f"  kalshi: {pages} event page(s){' (CAPPED)' if cursor else ''}, markets per league: "
        + _cats(seen_cats))
    log(f"  kalshi: {n_mkts} markets, {n_wide} with spread >= {args.min_spread:.2f}, "
        f"{n_window} in window, {n_traded} traded, {len(rows)} qualified")
    return rows


# ----------------------------------------------------------------------------- Poly

def _poly_event_time(m: dict, now: datetime) -> datetime | None:
    """Game start for game markets. Futures carry the season start as gameStartTime
    (already past), so they use endDate instead, as do markets without a start.
    Exception: F1 race markets are typed FUTURE but have a race date in the slug
    and the race start as gameStartTime, which is what they use."""
    start = parse_ts(m.get("gameStartTime"))
    futures = (m.get("sportsMarketTypeV2") == "SPORTS_MARKET_TYPE_FUTURE"
               or (m.get("marketType") or "").lower() == "futures")
    if futures and start is not None and start > now and _SLUG_DATE.search(m["slug"]):
        return start
    if futures or start is None:
        return parse_ts(m.get("endDate")) or start
    return start


# Poly's question doesn't say which period a market covers (full-game and
# first-half spreads read the same); sportsMarketType does.
_PERIODS = [("first_half", "1st half"), ("second_half", "2nd half"),
            ("first_quarter", "1st quarter"), ("second_quarter", "2nd quarter"),
            ("third_quarter", "3rd quarter"), ("fourth_quarter", "4th quarter")]


def _poly_desc(m: dict) -> str:
    text = m.get("question") or m.get("titleShort") or m["slug"]
    pick = m.get("title") or ""          # outcome of a multi-outcome market (driver, team)
    if pick and pick.lower() not in text.lower():
        text = f"{text} | {pick}"
    kind = (m.get("sportsMarketType") or "").lower()
    for token, label in _PERIODS:
        if token in kind:
            return f"{text} [{label}]"
    return text


_POLY_PAGE_SIZE = 500
_POLY_SERVER_CATS = {"sports", "finance", "politics", "culture", "technology",
                     "science", "crypto", "economics"}


def _best_level(levels: list[dict] | None, pick, min_size: float = 0.0) -> tuple[float | None, float | None]:
    """Best (price, total size at that price) from Poly WS order book levels,
    ignoring fractional dust levels smaller than min_size."""
    by_px: dict[float, float] = {}
    for x in levels or []:
        px = quote_val(x.get("px"))
        qty = f2(x.get("qty"))
        if px is not None and qty is not None and qty > 0:
            by_px[px] = by_px.get(px, 0.0) + qty
    valid = [(px, qty) for px, qty in by_px.items() if qty >= min_size]
    if not valid:
        return None, None
    best_px = pick(px for px, _ in valid)
    return best_px, by_px[best_px]


_POLY_SMT_BY_SPORT = [
    ("Basketball", "basketball_team_full_game_winner"),
    ("Football", "football_team_full_game_winner"),
    ("Soccer", "soccer_team_full_time_winner"),
]


def _poly_event_rows(cli, args, log) -> list[Row]:
    """Fast Poly discovery via cli.events.list filtered by sportsMarketTypes.
    Returns result markets with full team/marketSides metadata in seconds (no 200k market scan)."""
    from sportalpha_arb import poly_rest
    now = datetime.now(timezone.utc)
    wide: list[Row] = []
    seen_cats: dict[str, int] = {}
    seen_slugs: set[str] = set()
    soccer_1x2: dict[str, dict[str, tuple[float | None, float | None]]] = {}
    n_mkts = n_wide = 0

    wanted_sports = {s.lower() for s in (args.sports or [])}
    for sport, smt in _POLY_SMT_BY_SPORT:
        if wanted_sports and sport.lower() not in wanted_sports:
            continue
        off = 0
        while off < 5000:
            params = {
                "closed": False,
                "sportsMarketTypes": [smt],
                "limit": 100,
                "offset": off,
                "orderBy": ["startDate"],
                "orderDirection": "asc",
            }
            r = poly_rest.scall(lambda p=params: cli.events.list(p))
            evs = r.get("events", r) if isinstance(r, dict) else r
            if not evs:
                break
            off += len(evs)
            for ev in evs:
                ev_start = parse_ts(ev.get("startTime") or ev.get("gameStartTime"))
                ev_title = (ev.get("title") or "").strip()
                ev_mkts = [
                    m for m in (ev.get("markets") or [])
                    if (m.get("sportsMarketType") or "").lower() == smt
                    and not _poly_is_advance(m)
                ]
                if not ev_mkts:
                    continue

                # For soccer 1X2, extract the two real teams from the non-draw markets' marketSides
                soccer_teams: list[tuple[str, str]] = []
                if sport == "Soccer":
                    for sm in ev_mkts:
                        for side in sm.get("marketSides") or []:
                            if side.get("long"):
                                tm = side.get("team") or {}
                                tn = (tm.get("name") or "").strip()
                                ta = (tm.get("abbreviation") or "").strip()
                                if tn and (tn, ta) not in soccer_teams:
                                    soccer_teams.append((tn, ta))

                for m in ev_mkts:
                    slug = m.get("slug") or ""
                    if not slug or slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                    code = (slug.split("-") + ["", ""])[1]
                    league = _POLY_LEAGUE.get(code)
                    if not args.all_leagues and not league:
                        continue
                    league = league or code or "-"
                    n_mkts += 1
                    seen_cats[league] = seen_cats.get(league, 0) + 1

                    bid, ask = clean_book(quote_val(m.get("bestBidQuote")), quote_val(m.get("bestAskQuote")))
                    gm = _GAME_ID.match(slug)
                    gkey = gm.group(1) if gm else (ev.get("slug") or slug)
                    if sport == "Soccer" and gkey:
                        soccer_1x2.setdefault(gkey, {})[slug] = (bid, ask)

                    event_time = parse_ts(m.get("gameStartTime")) or ev_start or parse_ts(m.get("endDate"))
                    if not _in_window(event_time, now, args):
                        continue
                    if not _qualifies(bid, ask, args):
                        continue
                    n_wide += 1

                    yes_team = no_team = yes_abbr = no_abbr = ""
                    is_draw = False
                    if sport == "Soccer":
                        for side in m.get("marketSides") or []:
                            if side.get("long"):
                                tm = side.get("team") or {}
                                yes_team = (tm.get("name") or "").strip()
                                yes_abbr = (tm.get("abbreviation") or "").strip()
                        last_tok = slug.rsplit("-", 1)[-1].lower()
                        is_draw = (last_tok == "draw" or not yes_team)
                        if is_draw:
                            yes_team = ""
                            if len(soccer_teams) >= 2:
                                yes_team, yes_abbr = soccer_teams[0]
                                no_team, no_abbr = soccer_teams[1]
                        else:
                            for tn, ta in soccer_teams:
                                if tn != yes_team:
                                    no_team, no_abbr = tn, ta
                                    break
                    else:
                        for side in m.get("marketSides") or []:
                            tm = side.get("team") or {}
                            tn = (tm.get("name") or side.get("description") or "").strip()
                            ta = (tm.get("abbreviation") or "").strip()
                            if side.get("long"):
                                yes_team, yes_abbr = tn, ta
                            else:
                                no_team, no_abbr = tn, ta

                    wide.append(Row(
                        "poly", "Sports", sport,
                        _poly_desc(m), slug, bid, ask,
                        close=parse_ts(m.get("endDate")), event_time=event_time,
                        league=league, game=ev_title or _poly_desc(m), game_key=gkey,
                        yes_team=yes_team, no_team=no_team,
                        yes_abbr=yes_abbr, no_abbr=no_abbr,
                        is_draw=is_draw, is_two_way_split=False,
                    ))
            if len(evs) < 100:
                break

    log(f"  poly: {n_mkts} result markets ({_cats(seen_cats)}), {n_wide} wide in window")

    # Fetch live multi-level WS snapshots for candidates + soccer siblings
    ws_slugs = list(dict.fromkeys(
        [r.key for r in wide]
        + [s for r in wide if r.game_key in soccer_1x2 for s in soccer_1x2[r.game_key]]
    ))
    snaps = asyncio.run(_poly_snapshots(cli, ws_slugs, args.ws_timeout, log))
    live_books: dict[str, tuple[float | None, float | None, float | None, float | None]] = {}
    for slug, d in snaps.items():
        rb, rbsz = _best_level(d.get("bids"), max, args.min_level_size)
        ra, rasz = _best_level(d.get("offers"), min, args.min_level_size)
        cb, ca = clean_book(rb, ra, rbsz, rasz, args.min_level_size)
        live_books[slug] = (cb, ca, rbsz if cb is not None else None, rasz if ca is not None else None)

    allow_untraded = bool(getattr(args, "allow_untraded", False))
    rows: list[Row] = []
    n_missing = n_narrowed = n_traded = n_filtered = 0
    for r in wide:
        d = snaps.get(r.key)
        if d is None:
            if not allow_untraded:
                n_missing += 1
                continue
            # Keep listing-level wide market if WS timed out on an empty book
            sib_map = soccer_1x2.get(r.game_key) or {}
            r.siblings = tuple(s for s in sib_map if s != r.key)
            rows.append(r)
            continue
        bid, ask, bsz, asz = live_books[r.key]
        sib_map = soccer_1x2.get(r.game_key) or {}
        sib_keys = tuple(s for s in sib_map if s != r.key)
        r.siblings = sib_keys
        sib_qs = [live_books[s][:2] if s in live_books else sib_map[s] for s in sib_keys]
        syn_bid, syn_ask = sibling_bounds(sib_qs, complete=(len(sib_keys) >= 2))
        if not _qualifies(bid, ask, args, syn_bid=syn_bid, syn_ask=syn_ask):
            n_narrowed += 1
            continue
        st = d.get("stats") or {}
        r.bid, r.ask = bid, ask
        r.bid_size, r.ask_size = bsz, asz
        r.last = quote_val(st.get("lastTradePx")) or None
        r.volume_total = f2(st.get("sharesTraded")) or 0.0
        r.open_interest = f2(st.get("openInterest"))
        r.last_trade_time = parse_ts(st.get("lastTradeSetTime"))
        if r.last is not None:
            n_traded += 1
        if not allow_untraded:
            if r.last is None:
                continue
            eff_ask_check = min(ask, syn_ask) if (ask is not None and syn_ask is not None) else (syn_ask if ask is None else ask)
            if r.volume_total < args.min_volume or not _price_ok(bid, eff_ask_check, r.last, args):
                n_filtered += 1
                continue
        rows.append(r)
    extra = f", {n_missing} without snapshot" if n_missing else ""
    log(f"  poly: {len(rows)} qualified ({n_traded} traded, {n_narrowed} narrowed on live book, "
        f"{n_filtered} filtered{extra})")
    return rows


def poly_rows(cli, args, log) -> list[Row]:
    if not args.include_futures and args.poly_categories == POLY_CATS:
        return _poly_event_rows(cli, args, log)
    from sportalpha_arb import poly_rest   # needs the Poly SDK; imported only when used
    now = datetime.now(timezone.utc)
    wide, seen_cats, seen_slugs, off, n_mkts, n_wide = [], {}, set(), 0, 0, 0
    # Track all 1X2 soccer siblings (game_key -> {slug: (bid, ask)}) for cross-validation
    soccer_1x2: dict[str, dict[str, tuple[float | None, float | None]]] = {}
    base_params: dict = {
        "active": True, "closed": False, "orderBy": ["id"], "orderDirection": "asc",
    }
    if args.poly_categories and all(c.lower() in _POLY_SERVER_CATS for c in args.poly_categories):
        base_params["categories"] = [c.lower() for c in args.poly_categories]
    capped_flag = False
    prog = Progress("poly: markets listed")
    while off < args.poly_max_scan:
        lim = min(_POLY_PAGE_SIZE, args.poly_max_scan - off)
        params = {**base_params, "limit": lim, "offset": off}
        r = poly_rest.scall(lambda p=params: cli.markets.list(p))
        batch = r.get("markets", r) if isinstance(r, dict) else r
        if not batch:
            break
        for m in batch:
            # offset paging can repeat a market when the list shifts; a repeated slug
            # would make the websocket reject its whole subscription batch
            if m["slug"] in seen_slugs:
                continue
            seen_slugs.add(m["slug"])
            cat = m.get("category") or "-"
            if not _cat_ok(cat, args.poly_categories):
                continue
            sport = m.get("eventSubcategory") or "-"
            if not _sport_ok(sport, args.sports):
                continue
            code = (m["slug"].split("-") + ["", ""])[1]
            league = _POLY_LEAGUE.get(code) or code or "-"
            if sport.lower() in LEAGUE_SPORTS and not args.all_leagues and code not in _POLY_LEAGUE:
                continue
            if _poly_is_advance(m):
                continue
            if not args.include_futures and not _poly_is_game(m, sport):
                continue
            n_mkts += 1
            seen_cats[league] = seen_cats.get(league, 0) + 1
            bid, ask = clean_book(quote_val(m.get("bestBidQuote")), quote_val(m.get("bestAskQuote")))
            gm = _GAME_ID.match(m["slug"])
            gkey = gm.group(1) if gm else ""
            if (m.get("sportsMarketType") or "").lower() == "soccer_team_full_time_winner" and gkey:
                soccer_1x2.setdefault(gkey, {})[m["slug"]] = (bid, ask)
            if not _qualifies(bid, ask, args):
                continue
            n_wide += 1
            event_time = _poly_event_time(m, now)
            if not _in_window(event_time, now, args):
                continue
            wide.append(Row("poly", cat.title(), sport.title(),
                            _poly_desc(m), m["slug"], bid, ask,
                            close=parse_ts(m.get("endDate")), event_time=event_time,
                            league=league, game_key=gkey))
        off += len(batch)
        prog.update(off, f"{n_mkts} markets, {n_wide} wide or empty, {len(wide)} in window")
        if len(batch) < lim:
            break
    else:
        capped_flag = True
    prog.done()
    capped = " (CAPPED, raise --poly-max-scan)" if capped_flag else ""
    log(f"  poly: scanned {off} markets{capped}, markets per league: {_cats(seen_cats)}")
    log(f"  poly: {n_mkts} markets, {n_wide} with spread >= {args.min_spread:.2f}, "
        f"{len(wide)} of those in the event window")

    # Last trade / volume aren't in the market list, and the per-market REST endpoints
    # allow only ~1 request / 2 s. One websocket subscription returns a full snapshot
    # (live book + stats) for every candidate in seconds instead.
    # Attach 1X2 soccer siblings and include them in the WS snapshot for live cross-check
    ws_slugs = list(dict.fromkeys(
        [r.key for r in wide]
        + [s for r in wide if r.game_key in soccer_1x2 for s in soccer_1x2[r.game_key]]
    ))
    snaps = asyncio.run(_poly_snapshots(cli, ws_slugs, args.ws_timeout, log))
    live_books: dict[str, tuple[float | None, float | None, float | None, float | None]] = {}
    for slug, d in snaps.items():
        rb, rbsz = _best_level(d.get("bids"), max, args.min_level_size)
        ra, rasz = _best_level(d.get("offers"), min, args.min_level_size)
        cb, ca = clean_book(rb, ra, rbsz, rasz, args.min_level_size)
        live_books[slug] = (cb, ca, rbsz if cb is not None else None, rasz if ca is not None else None)

    rows, n_missing, n_narrowed, n_traded, n_filtered = [], 0, 0, 0, 0
    for r in wide:
        d = snaps.get(r.key)
        if d is None:
            n_missing += 1           # can't tell whether it has traded
            continue
        bid, ask, bsz, asz = live_books[r.key]
        sib_map = soccer_1x2.get(r.game_key) or {}
        sib_keys = tuple(s for s in sib_map if s != r.key)
        r.siblings = sib_keys
        sib_qs = [live_books[s][:2] if s in live_books else sib_map[s] for s in sib_keys]
        syn_bid, syn_ask = sibling_bounds(sib_qs, complete=(len(sib_keys) >= 2))
        if not _qualifies(bid, ask, args, syn_bid=syn_bid, syn_ask=syn_ask):
            n_narrowed += 1          # the live book (or sibling implied odds) no longer qualifies
            continue
        st = d.get("stats") or {}
        r.bid, r.ask = bid, ask
        r.bid_size, r.ask_size = bsz, asz
        r.last = quote_val(st.get("lastTradePx")) or None
        if r.last is None:
            continue
        n_traded += 1
        r.volume_total = f2(st.get("sharesTraded")) or 0.0
        r.open_interest = f2(st.get("openInterest"))
        r.last_trade_time = parse_ts(st.get("lastTradeSetTime"))
        eff_ask_check = min(ask, syn_ask) if (ask is not None and syn_ask is not None) else (syn_ask if ask is None else ask)
        if r.volume_total < args.min_volume or not _price_ok(bid, eff_ask_check, r.last, args):
            n_filtered += 1
            continue
        rows.append(r)
    _poly_games(cli, rows)
    extra = f", {n_missing} without a snapshot (dropped)" if n_missing else ""
    log(f"  poly: {n_traded} traded, {len(rows)} qualified "
        f"({n_filtered} dropped by vol/price filter, {n_narrowed} narrowed on live book{extra})")
    return rows


_GAME_ID = re.compile(r"^[^-]+-(.+?-\d{4}-\d{2}-\d{2})(?:-|$)")
_EVENTS_SLUG_BATCH = 50


def _poly_games(cli, rows: list[Row]):
    """Fill game / game_key. Poly gives each spread / total its own event, so the
    game is read from the market slug instead: league code + team codes + date
    (asc-lg1-tou-psg-2026-12-04-fh-pos-2pt5 -> lg1-tou-psg-2026-12-04). That is
    also the slug of the game's main event, whose title names the game."""
    from sportalpha_arb import poly_rest
    for r in rows:
        m = _GAME_ID.match(r.key)
        r.game_key = m.group(1) if m else r.key
    want = sorted({r.game_key for r in rows})
    titles: dict = {}
    for i in range(0, len(want), _EVENTS_SLUG_BATCH):
        batch = want[i:i + _EVENTS_SLUG_BATCH]
        res = poly_rest.scall(lambda b=batch: cli.events.list({
            "slug": b, "limit": len(b)}))
        evs = res.get("events", res) if isinstance(res, dict) else res
        for e in evs or []:
            if e.get("slug"):
                titles[e["slug"]] = e.get("title") or ""
    for r in rows:
        r.game = titles.get(r.game_key) or r.title


# Poly websocket limits: 10 subscriptions per connection; 100 markets per subscription
_WS_BATCH, _WS_SUBS_PER_CONN = 100, 10


async def _poly_snapshots(cli, slugs: list[str], timeout: float, log) -> dict:
    """Market-data snapshots (book + stats) for `slugs`, over as many websocket
    connections as the per-connection subscription limit needs, in parallel."""
    if not slugs:
        return {}
    got: dict = {}
    errors: list = []
    per_conn = _WS_BATCH * _WS_SUBS_PER_CONN
    chunks = [slugs[i:i + per_conn] for i in range(0, len(slugs), per_conn)]
    done = asyncio.Event()

    def on_data(m):
        md = m.get("marketData") if isinstance(m, dict) else None
        slug = md.get("marketSlug") if isinstance(md, dict) else None
        if slug:
            got.setdefault(slug, md)

    async def one(chunk: list[str], n: int):
        ws = cli.ws.markets()
        closed = asyncio.Event()
        ws.on("market_data", on_data)
        ws.on("error", lambda e: errors.append(str(e)))
        ws.on("close", closed.set)
        await ws.connect()
        try:
            for i in range(0, len(chunk), _WS_BATCH):
                await ws.subscribe_market_data(f"wide-{n}-{i}", chunk[i:i + _WS_BATCH])
            waiters = [asyncio.create_task(done.wait()), asyncio.create_task(closed.wait())]
            _, pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass

    tasks = [asyncio.create_task(one(c, n)) for n, c in enumerate(chunks)]
    prog = Progress("poly: snapshots", len(slugs))
    t0 = time.monotonic()
    while len(got) < len(slugs) and time.monotonic() - t0 < timeout:
        if all(t.done() for t in tasks):     # every connection failed
            break
        prog.update(len(got))
        await asyncio.sleep(0.1)
    prog.done()
    done.set()
    for t in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(t, Exception):
            errors.append(f"{type(t).__name__}: {t}")
    if errors:
        log(f"  poly: websocket errors: " + "; ".join(sorted(set(errors))[:3]))
    return got


# --------------------------------------------------------------------------- output

_COLS = ["venue", "league", "game", "event_time", "hours_to_event", "markets",
         "volume_total", "key", "market_list", "quotes"]


def _fmt_quote(r: Row) -> str:
    b = f"{r.bid:.2f}({r.bid_size:.0f})" if r.bid is not None and r.bid_size is not None else (
        f"{r.bid:.2f}" if r.bid is not None else "-")
    a = f"{r.ask:.2f}({r.ask_size:.0f})" if r.ask is not None and r.ask_size is not None else (
        f"{r.ask:.2f}" if r.ask is not None else "-")
    spd = (0.99 if r.ask is None else r.ask) - (0.01 if r.bid is None else r.bid)
    la = f"{r.last:.2f}" if r.last is not None else "-"
    vol = f"{r.volume_total:.1f}" if r.volume_total is not None else "-"
    return f"{b}/{a} spd={spd:.2f} last={la} vol={vol}"


def _iso(t):
    return t.isoformat() if t else ""


def _seen_keys(log_dir: str) -> tuple[set[str], int]:
    """Every market key in the market_list column of earlier wide_spread CSVs."""
    keys, files = set(), sorted(glob.glob(os.path.join(log_dir, "wide_spread-*.csv")))
    for fn in files:
        with open(fn, newline="") as f:
            for g in csv.DictReader(f):
                keys.update(k.strip() for k in (g.get("market_list") or "").splitlines() if k.strip())
    return keys, len(files)


def write_csv(path: str, rows: list[Row], now: datetime) -> int:
    """One row per game; returns the number of games."""
    games: dict = {}
    for r in rows:
        games.setdefault((r.venue, r.league, r.game_key), []).append(r)
    out = []
    for (venue, league, key), rs in games.items():
        titles = [r.game for r in rs if r.game]
        t = min((r.event_time for r in rs if r.event_time), default=None)
        ordered = sorted(rs, key=lambda r: -(r.volume_total or 0))
        out.append({"venue": venue, "league": league,
                    "game": min(set(titles), key=lambda x: (-titles.count(x), len(x))) if titles else key,
                    "event_time": _iso(t),
                    "hours_to_event": round(_hours_to(t, now), 1) if t else "",
                    "markets": len(rs),
                    "volume_total": round(sum(r.volume_total or 0 for r in rs), 2),
                    "key": key, "_t": t or now,
                    # every qualifying market's key, one per line, largest volume first
                    "market_list": "\n".join(r.key for r in ordered),
                    "quotes": "\n".join(_fmt_quote(r) for r in ordered)})
    out.sort(key=lambda g: (g["venue"], -g["volume_total"], g["_t"]))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(out)
    return len(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--venue", choices=["kalshi", "poly", "both"], default="both")
    ap.add_argument("--min-spread", type=float, default=0.15,
                    help="ask - bid at least this; missing bid = 1c, missing ask = 99c (default 0.15)")
    ap.add_argument("--min-level-size", type=float, default=1.0,
                    help="ignore fractional dust book levels below this size (default 1.0)")
    ap.add_argument("--min-volume", type=float, default=0.0,
                    help="minimum total traded volume / shares (default 0 = any trade)")
    ap.add_argument("--min-price", type=float, default=0.10,
                    help="minimum last trade price to drop extreme underdogs (default 0.10)")
    ap.add_argument("--max-price", type=float, default=0.90,
                    help="maximum last trade price to drop extreme favorites (default 0.90)")
    ap.add_argument("--max-last-drop", type=float, default=0.15,
                    help="drop markets whose ask is at least this far below last trade; 0 = off (default 0.15)")
    ap.add_argument("--min-hours", type=float, default=24,
                    help="event at least this many hours away (default 24)")
    ap.add_argument("--max-hours", type=float, default=720,
                    help="event at most this many hours away (default 720 = 30 days; 0 = no cap)")
    ap.add_argument("--kalshi-categories", nargs="*", default=KALSHI_CATS,
                    help="default: Sports; the flag alone = all")
    ap.add_argument("--all-leagues", action="store_true",
                    help="soccer / basketball / football: every league, not only the LEAGUES whitelist")
    ap.add_argument("--include-futures", action="store_true",
                    help="every market type: futures, spreads, totals, props, ... (default: soccer / basketball / football result markets, motorsport race markets)")
    ap.add_argument("--sports", nargs="*", default=SPORTS,
                    help="default: Soccer Basketball Football Motorsport; the flag alone = every sport")
    ap.add_argument("--poly-categories", nargs="*", default=POLY_CATS,
                    help="default: sports; the flag alone = all")
    ap.add_argument("--kalshi-max-pages", type=int, default=300, help="Kalshi: /events pages (200 each)")
    ap.add_argument("--poly-max-scan", type=int, default=200000, help="Poly: max markets to page through")
    ap.add_argument("--ws-timeout", type=float, default=60, help="Poly: seconds to wait for snapshots")
    ap.add_argument("--no-dedup", action="store_true",
                    help="also write markets already listed in earlier logs/wide_spread-*.csv")
    ap.add_argument("--allow-untraded", action="store_true",
                    help="include empty / zero-volume books (used with ESPN anchor)")
    ap.add_argument("--out", default=None, help="CSV path (default logs/wide_spread-<time>.csv)")
    args = ap.parse_args()

    log = lambda *a: print(*a, file=sys.stderr)  # noqa: E731
    now = datetime.now(timezone.utc)
    log(f"######## {now:%Y-%m-%d %H:%M:%SZ}  ask - bid >= {args.min_spread * 100:.0f}c "
        f"(lvl >= {args.min_level_size:g}, vol >= {args.min_volume:g}, "
        f"last in {args.min_price:.2f}..{args.max_price:.2f}), event in {args.min_hours:g}h..."
        f"{(f'{args.max_hours:g}h' if args.max_hours else 'any')}")
    rows: list[Row] = []
    if args.venue in ("kalshi", "both"):
        init_kalshi()
        try:
            rows += kalshi_rows(args, log)
        except Exception as e:   # noqa: BLE001
            log(f"  kalshi failed: {e}")
    if args.venue in ("poly", "both"):
        try:
            rows += poly_rows(poly_client(), args, log)
        except Exception as e:   # noqa: BLE001
            log(f"  poly failed: {e}")

    log_dir = os.path.join(_REPO, "logs")
    if not args.no_dedup:
        seen, n_files = _seen_keys(log_dir)
        n_before = len(rows)
        rows = [r for r in rows if r.key not in seen]
        log(f"  dedup: {n_before - len(rows)} of {n_before} markets already in "
            f"{n_files} earlier CSV(s); {len(rows)} new")
        if not rows:
            print("-> nothing new, no CSV written")
            return
    path = args.out or os.path.join(log_dir, f"wide_spread-{time.strftime('%Y%m%d-%H%M%S')}.csv")
    n_games = write_csv(path, rows, now)
    print(f"-> {path}  ({n_games} games, {len(rows)} markets)")


if __name__ == "__main__":
    main()
