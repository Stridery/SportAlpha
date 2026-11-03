#!/usr/bin/env python3
"""Filter 1 — what just opened on Kalshi and/or Polymarket US, as TWO tables:

  1. NEW EVENTS     games / events listed for the first time: the earliest market
                    of the whole event opened inside the window. One row per event.
  2. ADDED MARKETS  older games / events that just got a new market type (BTTS,
                    totals, spreads, in-play lines, goalscorers ...). One row per
                    event x market type — not one per individual option.

Both are classified by category (sport / politics / entertainment / crypto ...).
Read-only: no orders.

  python scripts/new_markets.py                          # both venues, last 60 min
  python scripts/new_markets.py --since 20 --category sports
  python scripts/new_markets.py --category soccer --hide-live
  python scripts/new_markets.py --watch 60               # re-poll, append only unseen rows

Output: logs/new_events-<time>.csv and logs/added_markets-<time>.csv (--out-dir to
change; --watch appends to the same two files). The terminal shows counts per
venue / category / subcategory for each table, plus the rows themselves when a
table has at most --print-max rows (0 = never).

Times:
  opened       Kalshi market `open_time` (fallback `created_time`); Poly `createdAt`
  game_opened  when the whole event was first listed: Poly event `createdAt`; Kalshi
               earliest open_time over the event's markets and its game's main
               (winner) event
  time         start time: Poly `gameStartTime`; Kalshi sports from the milestones
               API (-6h .. +--kalshi-start-hours). Without one, Kalshi falls back to
               the expected expiration (≈ the event's END), marked "~".
  LIVE         the game already started (in-play markets)

Kalshi lists every market type of a game as its own event ("A vs B: Spread",
"A vs B: Goalscorer"); they are grouped per game via the milestones' main event.
For mutually exclusive events, sum(asks) < 1 means buying every outcome costs less
than the $1 payout (a model-free arb, before fees). Kalshi is queried by creation
time with --slack-hours of look-back, so a market created long before it opened is
missed.
"""
from __future__ import annotations

import argparse
import copy
import csv
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from sportalpha_arb import poly_rest  # noqa: E402
from sportalpha_arb.clients import (f2, init_kalshi, iso, kget, parse_ts,  # noqa: E402
                                    poly_client, quote_val)

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Poly market slug = {type prefix}-{event slug ending in the date}-{market suffix}
_POLY_EVENT_RE = re.compile(r"^[a-z0-9]+-(.+?-\d{4}-\d{2}-\d{2})")


@dataclass
class Event:
    """A game / event (or, as one of its `parts`, one market type of it)."""
    venue: str
    category: str               # Sports / Politics / Entertainment / Crypto / ...
    sub: str                    # sport (Soccer, Basketball, ...) or the venue's subcategory
    title: str
    key: str                    # Kalshi event ticker(s) / Poly event slug
    first_opened: datetime      # earliest NEW market (inside the window)
    last_opened: datetime
    time: datetime | None = None
    time_is_end: bool = False   # Kalshi fallback: expiration, not start
    game_opened: datetime | None = None   # earliest market of the whole event
    new_game: bool = True       # game_opened is inside the window
    types: list = field(default_factory=list)   # market types (Spread, Total, ...)
    n_markets: int = 0          # new markets in the window
    n_quoted: int = 0           # ... with a bid or an ask
    n_two_sided: int = 0        # ... with both
    volume: float | None = None
    sum_asks: float | None = None   # mutually exclusive events only
    examples: list = field(default_factory=list)
    parts: list = field(default_factory=list)   # per-market-type breakdown (game level only)

    def add_type(self, t):
        if t and t not in self.types:
            self.types.append(t)

    def add_end_time(self, t):
        """Fallback event time (Kalshi expiration) — only if no start time is known."""
        if t and (self.time is None or (self.time_is_end and t < self.time)):
            self.time, self.time_is_end = t, True

    def add(self, opened, t, bid, ask, vol, label):
        self.first_opened = min(self.first_opened, opened)
        self.last_opened = max(self.last_opened, opened)
        if t and (self.time is None or t < self.time):
            self.time = t
        self.n_markets += 1
        self.n_quoted += bid is not None or ask is not None
        self.n_two_sided += bid is not None and ask is not None
        if vol is not None:
            self.volume = (self.volume or 0) + vol
        if len(self.examples) < 3 and label:
            self.examples.append(label)

    def merge(self, o: "Event"):
        if o.key not in self.key.split(","):
            self.key += f",{o.key}"
        self.first_opened = min(self.first_opened, o.first_opened)
        self.last_opened = max(self.last_opened, o.last_opened)
        if o.time and (self.time is None or (self.time_is_end and not o.time_is_end)
                       or (self.time_is_end == o.time_is_end and o.time < self.time)):
            self.time, self.time_is_end = o.time, o.time_is_end
        if o.game_opened and (self.game_opened is None or o.game_opened < self.game_opened):
            self.game_opened = o.game_opened
        for t in o.types:
            self.add_type(t)
        self.n_markets += o.n_markets
        self.n_quoted += o.n_quoted
        self.n_two_sided += o.n_two_sided
        if o.volume is not None:
            self.volume = (self.volume or 0) + o.volume
        if self.sum_asks is None:
            self.sum_asks = o.sum_asks
        self.examples = (self.examples + o.examples)[:3]


def _game_of(parts: list) -> Event:
    """Combine an event's per-market-type parts into the event row."""
    g = copy.deepcopy(parts[0])
    for p in parts[1:]:
        g.merge(p)
    g.parts = parts
    for p in parts:              # parts share the event-level facts
        p.time, p.time_is_end, p.game_opened = g.time, g.time_is_end, g.game_opened
    return g


def _book(bid, ask, bsz=None, asz=None):
    """Drop empty book sides (0 size, or a 0 / 1 placeholder price)."""
    if bid is not None and (bid <= 0 or (bsz is not None and bsz <= 0)):
        bid = None
    if ask is not None and (ask >= 1 or ask <= 0 or (asz is not None and asz <= 0)):
        ask = None
    return bid, ask


def _cat_ok(e: Event, wanted: list[str]) -> bool:
    text = f"{e.category} {e.sub}".lower()
    return not wanted or any(w.lower() in text for w in wanted)


# --------------------------------------------------------------------------- Kalshi

_series: dict = {}               # series ticker -> (category, sub)
_kalshi_events: dict = {}        # event ticker -> event dict (cached across --watch polls)


def _kalshi_series():
    if not _series:
        for s in kget("/series").get("series") or []:
            tags = s.get("tags") or []
            _series[s["ticker"]] = (s.get("category") or "-", tags[0] if tags else "-")
    return _series


def _kalshi_starts(now: datetime, args):
    """From sports milestones starting -6h .. +N h:
    (event ticker -> start time, event ticker -> its game's main event ticker)."""
    starts, main_of, cursor, pages = {}, {}, "", 0
    horizon = now + timedelta(hours=args.kalshi_start_hours)
    while pages < 20:
        d = kget("/milestones", f"category=Sports&minimum_start_date={iso(now - timedelta(hours=6))}"
                 f"&limit=500" + (f"&cursor={cursor}" if cursor else ""))
        pages += 1
        batch = d.get("milestones") or []
        for m in batch:
            st = parse_ts(m.get("start_date"))
            rel = m.get("related_event_tickers") or []
            main = (m.get("details") or {}).get("main_game_event_ticker") or (rel[0] if rel else None)
            for t in rel:
                starts[t] = st
                main_of[t] = main
        cursor = d.get("cursor")
        if not cursor or not batch or (parse_ts(batch[-1].get("start_date")) or horizon) >= horizon:
            break
    return starts, main_of


def _earliest_open(ev: dict):
    opens = [parse_ts(m.get("open_time")) or parse_ts(m.get("created_time"))
             for m in ev.get("markets") or []]
    opens = [t for t in opens if t]
    return min(opens) if opens else None


def kalshi_events(cutoff: datetime, args, log) -> list[Event]:
    series = _kalshi_series()
    try:
        starts, main_of = _kalshi_starts(datetime.now(timezone.utc), args)
    except Exception:   # noqa: BLE001 - start times are cosmetic
        starts, main_of = {}, {}
    min_created = int((cutoff - timedelta(hours=args.slack_hours)).timestamp())
    base = f"status=open&mve_filter=exclude&limit=1000&min_created_ts={min_created}"
    out: dict = {}               # Kalshi event ticker -> Event (= one market type of a game)
    cursor, pages = "", 0
    while True:
        d = kget("/markets", base + (f"&cursor={cursor}" if cursor else ""))
        pages += 1
        for m in d.get("markets") or []:
            opened = parse_ts(m.get("open_time")) or parse_ts(m.get("created_time"))
            if not opened or opened < cutoff:
                continue
            et = m["event_ticker"]
            if et not in out:
                cat, sub = series.get(et.split("-")[0], ("-", "-"))
                out[et] = Event("kalshi", cat, sub, "", et, opened, opened)
            bid, ask = _book(f2(m.get("yes_bid_dollars")), f2(m.get("yes_ask_dollars")),
                             f2(m.get("yes_bid_size_fp")), f2(m.get("yes_ask_size_fp")))
            out[et].add(opened, None, bid, ask, f2(m.get("volume_fp")), m.get("yes_sub_title"))
            if et not in starts:
                out[et].add_end_time(parse_ts(m.get("expected_expiration_time")))
        cursor = d.get("cursor")
        if not cursor or pages >= 50:
            break

    # titles, game_opened, mutually-exclusive sum(asks): one GET per event (and per
    # game's main event), cached across polls, capped per poll
    fetched = 0

    def event(t):
        nonlocal fetched
        if t not in _kalshi_events and fetched < args.max_title_fetch:
            fetched += 1
            try:
                _kalshi_events[t] = kget(f"/events/{t}", "with_nested_markets=true").get("event") or {}
            except Exception:   # noqa: BLE001 - metadata only
                _kalshi_events[t] = {}
        return _kalshi_events.get(t) or {}

    groups: dict = {}
    for et, e in out.items():
        ev = event(et)
        title = ev.get("title") or (e.examples[0] if e.examples else et)
        e.title, _, typ = title.partition(": ")     # "A vs B: Spread" -> "A vs B", "Spread"
        e.add_type(typ or "Main")
        if et in starts:
            e.time, e.time_is_end = starts[et], False
        opens = [t for t in (_earliest_open(ev), e.first_opened) if t]
        main = main_of.get(et)
        if main and main != et:
            mo = _earliest_open(event(main))
            if mo:
                opens.append(mo)
        e.game_opened = min(opens)
        if ev.get("mutually_exclusive"):
            asks = [_book(None, f2(m.get("yes_ask_dollars")), None, f2(m.get("yes_ask_size_fp")))[1]
                    for m in ev.get("markets") or []]
            if asks and None not in asks:
                e.sum_asks = sum(asks)
        groups.setdefault(main or (e.category, e.sub, e.title), []).append(e)
    games = [_game_of(parts) for parts in groups.values()]
    for g in games:
        g.new_game = g.game_opened is None or g.game_opened >= cutoff
    log(f"  kalshi: {sum(e.n_markets for e in out.values())} new markets, {len(games)} games/events "
        f"({pages} page(s), {fetched} event lookups)")
    return games


# ----------------------------------------------------------------------------- Poly

_POLY_TYPES = {
    "SPORTS_MARKET_TYPE_DRAWABLE_OUTCOME": "Result", "SPORTS_MARKET_TYPE_MONEYLINE": "Moneyline",
    "SPORTS_MARKET_TYPE_TOTAL": "Total", "SPORTS_MARKET_TYPE_SPREAD": "Spread",
    "SPORTS_MARKET_TYPE_PROP": "Prop", "SPORTS_MARKET_TYPE_FUTURE": "Future",
}
_poly_meta: dict = {}            # event slug -> (title, createdAt) (cached across --watch polls)


def _poly_event_meta(cli, cutoff: datetime, args):
    """Titles + createdAt of events created in the window, newest first (one paged scan)."""
    off = 0
    while off < args.poly_max_scan:
        r = poly_rest.scall(lambda: cli.events.list({
            "limit": 100, "offset": off, "orderBy": ["id"], "orderDirection": "desc"}))
        batch = r.get("events", r) if isinstance(r, dict) else r
        if not batch:
            break
        for e in batch:
            _poly_meta.setdefault(e["slug"], (e.get("title") or e["slug"], parse_ts(e.get("createdAt"))))
        if min(parse_ts(e.get("createdAt")) or cutoff for e in batch) < cutoff:
            break
        off += 100


def poly_events(cli, cutoff: datetime, args, log) -> list[Event]:
    parts: dict = {}             # event slug -> {market type -> Event}
    three_way: dict = {}         # event slug -> asks of its 3-way result legs
    off, n_new = 0, 0
    while off < args.poly_max_scan:
        r = poly_rest.scall(lambda: cli.markets.list({
            "limit": 100, "offset": off, "orderBy": ["id"], "orderDirection": "desc",
            "active": True, "closed": False}))
        batch = r.get("markets", r) if isinstance(r, dict) else r
        if not batch:
            break
        newest = None
        for m in batch:
            created = parse_ts(m.get("createdAt"))
            if created and (newest is None or created > newest):
                newest = created
            if not created or created < cutoff:
                continue
            n_new += 1
            mt = _POLY_EVENT_RE.match(m["slug"])
            key = mt.group(1) if mt else m["slug"]
            typ = _POLY_TYPES.get(m.get("sportsMarketTypeV2") or "", m.get("marketType") or "-")
            ev = parts.setdefault(key, {})
            if typ not in ev:
                ev[typ] = Event("poly", (m.get("category") or "-").title(),
                                (m.get("eventSubcategory") or "-").title(), "", key, created, created,
                                types=[typ])
            bid, ask = _book(quote_val(m.get("bestBidQuote")), quote_val(m.get("bestAskQuote")))
            ev[typ].add(created, parse_ts(m.get("gameStartTime")), bid, ask, None,
                        m.get("titleShort") or m.get("question"))
            if m.get("sportsMarketTypeV2") == "SPORTS_MARKET_TYPE_DRAWABLE_OUTCOME":
                three_way.setdefault(key, []).append(ask)
        if newest is None or newest < cutoff:
            break                       # ordered by id desc: everything further is older
        off += 100
    _poly_event_meta(cli, cutoff, args)
    fetched = 0
    games = []
    for key, by_type in parts.items():
        if key not in _poly_meta and fetched < args.max_title_fetch:
            fetched += 1
            try:
                full = poly_rest.scall(lambda: cli.events.retrieve_by_slug(key))
                full = full.get("event", full)
                _poly_meta[key] = (full.get("title") or "", parse_ts(full.get("createdAt")))
            except Exception:   # noqa: BLE001 - metadata only
                _poly_meta[key] = ("", None)
        title, created = _poly_meta.get(key, ("", None))
        ps = list(by_type.values())
        for p in ps:
            p.title = title or (p.examples[0] if p.examples else key)
            p.game_opened = min(t for t in (created, p.first_opened) if t)
        asks = three_way.get(key)
        if asks and len(asks) == 3 and None not in asks:
            by_type["Result"].sum_asks = sum(asks)
        g = _game_of(ps)
        g.new_game = g.game_opened >= cutoff
        games.append(g)
    log(f"  poly: {n_new} new markets, {len(games)} events ({fetched} event lookups)")
    return games


# --------------------------------------------------------------------------- output

def _ago(t: datetime, now: datetime) -> str:
    m = (now - t).total_seconds() / 60
    if m < 120:
        return f"{m:.0f}m ago"
    return f"{m / 60:.1f}h ago" if m < 48 * 60 else f"{m / 1440:.1f}d ago"


def _is_live(e: Event, now) -> bool:
    """A sports game that already kicked off (non-sports 'start' = contract period start)."""
    return e.category.lower() == "sports" and bool(e.time) and not e.time_is_end and e.time <= now


def _when(e: Event, now) -> str:
    if not e.time:
        return "-"
    if _is_live(e, now):
        return f"{e.time:%m-%d %H:%MZ} LIVE"
    h = (e.time - now).total_seconds() / 3600
    rel = f"{h:+.1f}h" if abs(h) <= 48 else f"{h / 24:+.0f}d"
    fmt = "%m-%d %H:%MZ" if abs(h) <= 48 else "%Y-%m-%d"
    return f"{e.time:{fmt}}{'~' if e.time_is_end else ' '}({rel})"


def _sort_key(e: Event):
    return (e.category, e.sub, -e.first_opened.timestamp())


def print_summary(rows: list[Event], unit: str):
    counts: dict = {}
    for e in rows:
        c = counts.setdefault((e.venue, e.category, e.sub), [0, 0])
        c[0] += 1
        c[1] += e.n_markets
    print(f"   {'venue':7} {'category':24} {'sub':18} {unit:>8} {'markets':>8}")
    for (v, c, s), (ne, nm) in sorted(counts.items(), key=lambda kv: (kv[0][1], -kv[1][0])):
        print(f"   {v:7} {c[:24]:24} {s[:18]:18} {ne:8d} {nm:8d}")


def print_rows(rows: list[Event], now: datetime, added: bool):
    last = None
    for e in sorted(rows, key=_sort_key):
        if (e.category, e.sub) != last:
            last = (e.category, e.sub)
            print(f"\n   -- {e.category} / {e.sub}")
        arb = "  <-- sum(asks) < 1" if e.sum_asks is not None and e.sum_asks < 1 else ""
        what = f"{e.types[0] if e.types else '-':16.16}" if added else f"[{', '.join(e.types)[:40]}]"
        listed = f"  (event listed {_ago(e.game_opened, now)})" if added and e.game_opened else ""
        print(f"   {e.venue:6} {_ago(e.first_opened, now):>9}  {_when(e, now):22} "
              f"{e.n_markets:3d} mkts ({e.n_two_sided:3d} 2-sided)  {e.title[:55]:55}  {what}{arb}{listed}")


_COLS_NEW = ["venue", "category", "sub", "title", "game_opened", "time", "live", "types",
             "n_markets", "n_quoted", "n_two_sided", "volume", "sum_asks", "key", "examples"]
_COLS_ADDED = ["venue", "category", "sub", "title", "market_type", "opened", "last_opened",
               "game_opened", "time", "live", "n_markets", "n_quoted", "n_two_sided", "volume",
               "sum_asks", "key", "examples"]


def _iso(t):
    return t.isoformat() if t else ""


def write_csv(path: str, rows: list[Event], cols: list[str], now: datetime):
    new = not os.path.exists(path)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            w.writeheader()
        for e in sorted(rows, key=_sort_key):
            w.writerow({
                "venue": e.venue, "category": e.category, "sub": e.sub, "title": e.title,
                "game_opened": _iso(e.game_opened), "opened": _iso(e.first_opened),
                "last_opened": _iso(e.last_opened),
                "time": _iso(e.time) + ("~" if e.time and e.time_is_end else ""),
                "live": _is_live(e, now), "types": ", ".join(e.types),
                "market_type": e.types[0] if e.types else "",
                "n_markets": e.n_markets, "n_quoted": e.n_quoted, "n_two_sided": e.n_two_sided,
                "volume": e.volume, "sum_asks": e.sum_asks, "key": e.key,
                "examples": " | ".join(e.examples)})


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", type=float, default=60, help="minutes: markets opened within this (default 60)")
    ap.add_argument("--venue", choices=["kalshi", "poly", "both"], default="both")
    ap.add_argument("--category", nargs="*", default=[],
                    help="substring filter on category / subcategory: sports soccer politics crypto ...")
    ap.add_argument("--hide-live", action="store_true", help="drop games that already started (in-play markets)")
    ap.add_argument("--quoted-only", action="store_true", help="only rows with at least one quoted market")
    ap.add_argument("--print-max", type=int, default=40,
                    help="also print a table's rows when it has at most this many (0 = never)")
    ap.add_argument("--out-dir", default=os.path.join(_REPO, "logs"), help="where the two CSVs go (default logs/)")
    ap.add_argument("--watch", type=float, default=0, help="re-poll every N seconds, append only unseen rows")
    ap.add_argument("--slack-hours", type=float, default=6,
                    help="Kalshi: also scan markets created this long before the cutoff (default 6)")
    ap.add_argument("--kalshi-start-hours", type=float, default=72,
                    help="Kalshi: look up start times for games up to this far ahead (default 72)")
    ap.add_argument("--max-title-fetch", type=int, default=400, help="cap on event lookups per poll")
    ap.add_argument("--poly-max-scan", type=int, default=5000, help="Poly: max markets / events to page through")
    args = ap.parse_args()

    log = lambda *a: print(*a, file=sys.stderr)  # noqa: E731
    cli = None
    if args.venue in ("kalshi", "both"):
        init_kalshi()
    if args.venue in ("poly", "both"):
        cli = poly_client()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path_new = os.path.join(args.out_dir, f"new_events-{stamp}.csv")
    path_added = os.path.join(args.out_dir, f"added_markets-{stamp}.csv")

    seen: set = set()
    first = True
    while True:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=args.since)
        games: list[Event] = []
        if args.venue in ("kalshi", "both"):
            try:
                games += kalshi_events(cutoff, args, log)
            except Exception as e:   # noqa: BLE001
                log(f"  kalshi failed: {e}")
        if cli is not None:
            try:
                games += poly_events(cli, cutoff, args, log)
            except Exception as e:   # noqa: BLE001
                log(f"  poly failed: {e}")

        def keep(e):
            return (_cat_ok(e, args.category) and (e.n_quoted or not args.quoted_only)
                    and not (args.hide_live and _is_live(e, now)))

        new_rows = [g for g in games if g.new_game and keep(g)]
        added_rows = [p for g in games if not g.new_game for p in g.parts if keep(p)]
        ids = {id(e): ("new", e.venue, e.key) for e in new_rows}
        ids.update({id(p): ("added", p.venue, p.key, p.types[0]) for p in added_rows})
        new_rows = [e for e in new_rows if ids[id(e)] not in seen]
        added_rows = [p for p in added_rows if ids[id(p)] not in seen]
        seen.update(ids.values())

        if new_rows or added_rows or first:
            tag = "" if first else " (unseen since last poll)"
            print(f"\n######## {now:%Y-%m-%d %H:%M:%SZ}  opened within {args.since:g} min{tag}")
            for rows, title, unit, path, cols, added in (
                    (new_rows, "NEW EVENTS (first listed in the window)", "events", path_new, _COLS_NEW, False),
                    (added_rows, "ADDED MARKETS (new market types on older events)", "rows", path_added,
                     _COLS_ADDED, True)):
                print(f"\n== {title}: {len(rows)}")
                if not rows:
                    continue
                print_summary(rows, unit)
                if len(rows) <= args.print_max:
                    print_rows(rows, now, added)
                write_csv(path, rows, cols, now)
                print(f"\n   -> {path}")
        first = False
        if not args.watch:
            break
        sys.stdout.flush()
        time.sleep(args.watch)


if __name__ == "__main__":
    main()
