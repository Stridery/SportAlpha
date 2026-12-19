"""Stateless in-memory ESPN probability anchor (DraftKings vig-free odds + ESPN Predictor).

Supports both Polymarket US and Kalshi result markets across verified mainstream leagues:
  - Two-way: NBA, WNBA, NCAA Basketball (M/W), NFL, NCAA Football (FBS/FCS)
    Priority: DraftKings vig-free moneyline (scoreboard -> summary.pickcenter)
              -> ESPN Predictor (summary.predictor, BPI/FPI).
  - Three-way Soccer: mainstream pro & international leagues via soccer/all/scoreboard
    Priority: DraftKings vig-free 3-way moneyline (home / draw / away).

No local files, no persistence — all caches live purely in process RAM with TTLs.
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import gzip
import json
import re
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass

from .exec_types import MarketMeta

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports"
_SSL_CTX = ssl.create_default_context()

# Mainstream two-way sports: SportAlpha league name -> (ESPN path, groups list)
TWO_WAY_LEAGUES: dict[str, tuple[str, list[int | None]]] = {
    "NBA": ("basketball/nba", [None]),
    "WNBA": ("basketball/wnba", [None]),
    "NCAA Basketball": ("basketball/mens-college-basketball", [50]),
    "NCAA Basketball (W)": ("basketball/womens-college-basketball", [50]),
    "NFL": ("football/nfl", [None]),
    "NCAA Football": ("football/college-football", [80, 81]),
}

# Verified mainstream soccer leagues with ESPN DraftKings 3-way odds (in-season)
SOCCER_LEAGUES: set[str] = {
    "Premier League",
    "La Liga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    "Champions League",
    "Champions League (W)",
    "Europa League",
    "Conference League",
    "World Cup",
    "Euros",
    "UEFA Nations League",
    "Copa America",
    "AFCON",
    "Gold Cup",
    "CONCACAF Nations League",
    "MLS",
    "Brasileirao",
    "Liga MX",
    "Argentina Primera",
    "WSL",
    "Liga F",
    "NWSL",
}

ANCHORED_LEAGUES: set[str] = set(TWO_WAY_LEAGUES) | SOCCER_LEAGUES

# Common Kalshi / Poly team name aliases -> normalized ESPN equivalents
_TWO_WAY_ALIASES: dict[str, str] = {
    "los angeles c": "la clippers",
    "la c": "la clippers",
    "los angeles l": "los angeles lakers",
    "la l": "los angeles lakers",
    "new york n": "new york knicks",
    "ny knicks": "new york knicks",
    "golden state": "golden state warriors",
    "gs": "golden state",
    "oklahoma city": "oklahoma city thunder",
    "san antonio": "san antonio spurs",
    "new orleans": "new orleans pelicans",
    "va tech": "virginia tech",
    "ga tech": "georgia tech",
    "nm state": "new mexico state",
    "n c state": "nc state",
    "nc state": "nc state",
    "ole miss": "ole miss",
    "uconn": "uconn",
    "umass": "massachusetts",
    "utsa": "utsa",
    "utep": "utep",
    "unlv": "unlv",
    "uab": "uab",
    "ucf": "ucf",
    "usc": "usc",
    "lsu": "lsu",
    "smu": "smu",
    "tcu": "tcu",
    "byu": "byu",
    "vcu": "vcu",
    "fiu": "fiu",
    "fau": "fau",
    "ut martin": "ut martin",
    "tennessee martin": "ut martin",
    "cal state northridge": "cal state northridge",
    "csun": "cal state northridge",
    "louisiana monroe": "ul monroe",
    "ul monroe": "ul monroe",
    "central ark": "central arkansas",
    "se missouri state": "southeast missouri state",
    "southeast missouri": "southeast missouri state",
    "east texas a m": "east texas a m",
}

_SOCCER_ALIASES: dict[str, str] = {
    "bilbao": "athletic club",
    "athletic bilbao": "athletic club",
    "man utd": "manchester united",
    "man united": "manchester united",
    "man city": "manchester city",
    "spurs": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "brighton": "brighton hove albion",
    "west ham": "west ham united",
    "newcastle": "newcastle united",
    "nottm forest": "nottingham forest",
    "nott forest": "nottingham forest",
    "inter": "internazionale",
    "inter milan": "internazionale",
    "ac milan": "milan",
    "psg": "paris saint germain",
    "paris sg": "paris saint germain",
    "bayern": "bayern munich",
    "dortmund": "borussia dortmund",
    "leverkusen": "bayer leverkusen",
    "rb leipzig": "rb leipzig",
    "gladbach": "borussia monchengladbach",
    "atletico": "atletico madrid",
    "betis": "real betis",
    "sociedad": "real sociedad",
    "celta": "celta vigo",
}

_LEGAL_FORM = frozenset(
    "fc cf cd sc ac afc cfc sk fk bk if ff as ss us ud sd rc rcd ca cs sv "
    "club de la el los las le of the and al vfl vfb tsg fsv scf rcd".split()
)


@dataclass(frozen=True)
class FairQuote:
    """Resolved YES-side fair win probability from ESPN."""

    prob_yes: float          # 0 < prob_yes < 1
    source: str              # "dk" (DraftKings vig-free) | "pred" (ESPN Predictor)
    espn_event_id: str
    espn_sport: str
    updated_ts: float
    jump_blocked: bool = False   # True if >35c jump detected within 6h


def norm(s: str | None) -> str:
    """Normalize team name: ASCII, lowercase, strip (W), expand 'st.'/'mt.' abbreviations."""
    if not s:
        return ""
    t = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\(w\)|\bwomen'?s?\b", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    t = re.sub(r"\bst\b", "state", t)
    t = re.sub(r"\bmt\b", "mount", t)
    t = re.sub(r"\bark\b", "arkansas", t)
    t = re.sub(r"\bva\b", "virginia", t)
    t = re.sub(r"\bga\b", "georgia", t)
    t = re.sub(r"\bfla\b", "florida", t)
    t = re.sub(r"\bconn\b", "connecticut", t)
    t = re.sub(r"\bmiss\b", "mississippi", t)
    t = re.sub(r"\btenn\b", "tennessee", t)
    t = re.sub(r"\bcal\b", "california", t)
    t = re.sub(r"\s+", " ", t).strip()
    return _TWO_WAY_ALIASES.get(t, t)


def soccer_words(name: str | None) -> frozenset[str]:
    """Club name -> frozenset of meaningful lowercase words (legal forms stripped)."""
    if not name:
        return frozenset()
    raw = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    raw = re.sub(r"\(w\)|\bwomen'?s?\b|\bfemenino\b|\bfeminine\b|\bfrauen\b", " ", raw)
    cleaned = re.sub(r"[^a-z0-9]+", " ", raw).strip()
    cleaned = _SOCCER_ALIASES.get(cleaned, cleaned)
    tokens = cleaned.split()
    filtered = frozenset(t for t in tokens if t not in _LEGAL_FORM and len(t) > 1)
    return filtered or frozenset(tokens)


def american_to_prob(odds_val) -> float | None:
    """American odds ('+200', '-175', 'EVEN') -> raw implied probability (incl. vig)."""
    s = str(odds_val or "").strip().upper()
    if s in ("EVEN", "EV"):
        return 0.5
    try:
        v = float(s)
    except ValueError:
        return None
    if abs(v) < 100:
        return None
    return 100.0 / (v + 100.0) if v > 0 else (-v) / (-v + 100.0)


def parse_two_way_dk(odds_list: list | None) -> tuple[float | None, str, str]:
    """Extract (vig-free away win prob, away_team_id, home_team_id) from ESPN odds/pickcenter."""
    for o in odds_list or []:
        if not isinstance(o, dict):
            continue
        ml = o.get("moneyline") or {}
        ato, hto = o.get("awayTeamOdds") or {}, o.get("homeTeamOdds") or {}
        qa = american_to_prob(((ml.get("away") or {}).get("close") or {}).get("odds"))
        qh = american_to_prob(((ml.get("home") or {}).get("close") or {}).get("odds"))
        if qa is None or qh is None:
            qa = american_to_prob(ato.get("moneyLine"))
            qh = american_to_prob(hto.get("moneyLine"))
        if qa is not None and qh is not None and qa + qh > 0:
            aid = str(ato.get("teamId") or ((ato.get("team") or {}).get("id")) or "")
            hid = str(hto.get("teamId") or ((hto.get("team") or {}).get("id")) or "")
            return qa / (qa + qh), aid, hid
    return None, "", ""


def parse_three_way_dk(odds_list: list | None) -> list[float] | None:
    """Extract vig-free [p_home, p_draw, p_away] from ESPN soccer odds/pickcenter."""
    for o in odds_list or []:
        if not isinstance(o, dict):
            continue
        ml = o.get("moneyline") or {}
        q = [
            american_to_prob(((ml.get(k) or {}).get("close") or {}).get("odds"))
            for k in ("home", "draw", "away")
        ]
        if None not in q and sum(q) > 0:
            tot = sum(q)
            return [x / tot for x in q]
    return None


def _http_get_json(url: str, timeout: float = 20.0, retries: int = 2) -> dict:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"},
            )
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip" and raw:
                    raw = gzip.decompress(raw)
                return json.loads(raw) if raw and raw.strip() else {}
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return {}
        except Exception:  # noqa: BLE001
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            return {}
    return {}


def _iso_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _team_keys(t: dict) -> set[str]:
    out: set[str] = set()
    for field in ("location", "shortDisplayName", "displayName", "name", "abbreviation"):
        v = norm(t.get(field))
        if v:
            out.add(v)
    return out


def _pick_by_team_id(ev: dict, by_id: dict[str, float] | None, yes_is_home: bool) -> float | None:
    """Resolve YES team prob via explicit ESPN teamId (immune to neutral-site home/away flips)."""
    if not by_id:
        return None
    tid = ev.get("H_id") if yes_is_home else ev.get("A_id")
    if tid and tid in by_id:
        return by_id[tid]
    v = by_id.get("__away__")
    if v is None:
        return None
    return (1.0 - v) if yes_is_home else v


def _name_matches_set(name_norm: str, abbr_norm: str, key_set: set[str]) -> bool:
    if name_norm and name_norm in key_set:
        return True
    if abbr_norm and abbr_norm in key_set:
        return True
    # Substring word match for long names (e.g., "portland trail blazers" vs "portland")
    if name_norm and len(name_norm) >= 4:
        for k in key_set:
            if len(k) >= 4 and (
                re.search(r"\b" + re.escape(name_norm) + r"\b", k)
                or re.search(r"\b" + re.escape(k) + r"\b", name_norm)
            ):
                return True
    return False


def _soccer_same(w: frozenset[str], sets: list[frozenset[str]]) -> bool:
    if not w:
        return False
    return any(b and (w <= b or b <= w) for b in sets)


class ESPNAnchor:
    """In-memory ESPN odds & predictor resolver (completely stateless across restarts)."""

    def __init__(
        self,
        schedule_ttl: float = 1800.0,
        summary_ttl: float = 1800.0,
        max_days_ahead: int = 21,
        max_workers: int = 8,
    ) -> None:
        self.schedule_ttl = schedule_ttl
        self.summary_ttl = summary_ttl
        self.max_days_ahead = max_days_ahead
        self.max_workers = max_workers

        self._lock = threading.Lock()
        self._tw_ts: float = 0.0
        self._tw_events: list[dict] = []
        self._soc_ts: float = 0.0
        self._soc_events: list[dict] = []
        # event_id -> (ts, source, by_id_or_p3)
        self._summary_cache: dict[str, tuple[float, str, dict[str, float] | list[float] | None]] = {}
        # market_key -> (ts, prob_yes) for >35c jump circuit breaker
        self._baseline: dict[str, tuple[float, float]] = {}

    def refresh_schedules(self, force: bool = False) -> tuple[int, int]:
        """Refresh two-way & soccer ESPN schedules if TTL expired. Returns (n_tw, n_soc)."""
        now = time.time()
        need_tw = force or not self._tw_events or (now - self._tw_ts >= self.schedule_ttl)
        need_soc = force or not self._soc_events or (now - self._soc_ts >= self.schedule_ttl)
        if not need_tw and not need_soc:
            return len(self._tw_events), len(self._soc_events)

        d0 = dt.datetime.now(dt.timezone.utc).date()

        if need_tw:
            jobs = [
                (lg, path, grp, d0 + dt.timedelta(days=k))
                for lg, (path, groups) in TWO_WAY_LEAGUES.items()
                for k in range(-1, self.max_days_ahead + 1)
                for grp in groups
            ]

            def _fetch_tw(job):
                lg, path, grp, day = job
                q = f"&groups={grp}&limit=500" if grp else ""
                d = _http_get_json(f"{ESPN_BASE}/{path}/scoreboard?dates={day:%Y%m%d}{q}")
                return lg, path, d.get("events") or []

            tw_events: list[dict] = []
            seen: set[tuple[str, str]] = set()
            with cf.ThreadPoolExecutor(max_workers=self.max_workers) as ex:
                for lg, path, evs in ex.map(_fetch_tw, jobs):
                    for e in evs:
                        eid = str(e.get("id") or "")
                        if not eid or (lg, eid) in seen:
                            continue
                        seen.add((lg, eid))
                        tip = _iso_ts(e.get("date"))
                        if tip is None:
                            continue
                        comp = (e.get("competitions") or [{}])[0]
                        comps = comp.get("competitors") or []
                        aw = [x for x in comps if x.get("homeAway") == "away"]
                        hm = [x for x in comps if x.get("homeAway") == "home"]
                        if not aw or not hm:
                            continue
                        A, H = aw[0].get("team") or {}, hm[0].get("team") or {}
                        A_id, H_id = str(A.get("id") or ""), str(H.get("id") or "")
                        dk, dk_aid, dk_hid = parse_two_way_dk(comp.get("odds"))
                        dk_by_id = None
                        if dk is not None:
                            oa_id, oh_id = dk_aid or A_id, dk_hid or H_id
                            dk_by_id = {"__away__": dk}
                            if oa_id and oh_id:
                                dk_by_id[oa_id] = dk
                                dk_by_id[oh_id] = 1.0 - dk
                        tw_events.append({
                            "lg": lg,
                            "sport": path,
                            "id": eid,
                            "tip": tip,
                            "A": _team_keys(A),
                            "H": _team_keys(H),
                            "A_id": A_id,
                            "H_id": H_id,
                            "dk_by_id": dk_by_id,
                        })
            if tw_events:
                with self._lock:
                    self._tw_events = tw_events
                    self._tw_ts = time.time()

        if need_soc:
            def _fetch_soc(k: int):
                day = d0 + dt.timedelta(days=k)
                d = _http_get_json(f"{ESPN_BASE}/soccer/all/scoreboard?dates={day:%Y%m%d}&limit=1000")
                return d.get("events") or []

            soc_events: list[dict] = []
            seen_s: set[str] = set()
            with cf.ThreadPoolExecutor(max_workers=self.max_workers) as ex:
                for evs in ex.map(_fetch_soc, range(-1, self.max_days_ahead + 1)):
                    for e in evs:
                        eid = str(e.get("id") or "")
                        if not eid or eid in seen_s:
                            continue
                        seen_s.add(eid)
                        tip = _iso_ts(e.get("date"))
                        if tip is None:
                            continue
                        comp = (e.get("competitions") or [{}])[0]
                        by_ha = {x.get("homeAway"): x.get("team") or {} for x in (comp.get("competitors") or [])}
                        if "home" not in by_ha or "away" not in by_ha:
                            continue
                        names_fn = lambda t: [
                            soccer_words(t.get(f))
                            for f in ("displayName", "shortDisplayName", "location", "name")
                            if t.get(f)
                        ]
                        p3 = parse_three_way_dk(comp.get("odds"))
                        soc_events.append({
                            "id": eid,
                            "sport": "soccer/all",
                            "tip": tip,
                            "H": names_fn(by_ha["home"]),
                            "A": names_fn(by_ha["away"]),
                            "p3": p3,
                        })
            if soc_events:
                with self._lock:
                    self._soc_events = soc_events
                    self._soc_ts = time.time()

        return len(self._tw_events), len(self._soc_events)

    def _match_two_way(self, meta: MarketMeta) -> tuple[dict, bool] | None:
        """Return (espn_event, yes_is_home) or None."""
        if meta.kickoff is None:
            return None
        tip_ts = meta.kickoff.timestamp()
        near = [
            e for e in self._tw_events
            if e["lg"] == meta.league and abs(e["tip"] - tip_ts) < 6 * 3600
        ]
        if not near:
            return None

        y_name, y_abbr = norm(meta.yes_team), norm(meta.yes_abbr)
        n_name, n_abbr = norm(meta.no_team), norm(meta.no_abbr)

        # If no_team missing (e.g. Kalshi), parse from game title "TeamA vs TeamB"
        if not n_name and meta.game:
            parts = re.split(r"\s+(?:vs\.?|at|@)\s+", meta.game, flags=re.I)
            if len(parts) == 2:
                p0, p1 = norm(parts[0]), norm(parts[1])
                if y_name and (y_name == p0 or y_name in p0 or p0 in y_name):
                    n_name = p1
                elif y_name and (y_name == p1 or y_name in p1 or p1 in y_name):
                    n_name = p0
                elif not y_name:
                    y_name, n_name = p0, p1

        # Pass 1: exact both-teams match (away/home or flipped)
        hits: list[tuple[dict, bool]] = []
        for e in near:
            if _name_matches_set(y_name, y_abbr, e["A"]) and _name_matches_set(n_name, n_abbr, e["H"]):
                hits.append((e, False))
            elif _name_matches_set(y_name, y_abbr, e["H"]) and _name_matches_set(n_name, n_abbr, e["A"]):
                hits.append((e, True))
        if len(hits) == 1:
            return hits[0]

        # Pass 2: unique single-team match in the ±6h window (catches minor spelling diffs on opponent)
        if y_name or n_name:
            cand: list[tuple[dict, bool]] = []
            for e in near:
                ya = _name_matches_set(y_name, y_abbr, e["A"]) if (y_name or y_abbr) else False
                yh = _name_matches_set(y_name, y_abbr, e["H"]) if (y_name or y_abbr) else False
                na = _name_matches_set(n_name, n_abbr, e["A"]) if (n_name or n_abbr) else False
                nh = _name_matches_set(n_name, n_abbr, e["H"]) if (n_name or n_abbr) else False
                if (ya or nh) and not (yh or na):
                    cand.append((e, False))
                elif (yh or na) and not (ya or nh):
                    cand.append((e, True))
            if len(cand) == 1:
                return cand[0]
        return None

    def _match_soccer(self, meta: MarketMeta) -> tuple[dict, int] | None:
        """Return (espn_soccer_event, outcome_idx: 0=home, 1=draw, 2=away) or None."""
        if meta.kickoff is None:
            return None
        tip_ts = meta.kickoff.timestamp()
        near = [e for e in self._soc_events if abs(e["tip"] - tip_ts) < 6 * 3600]
        if not near:
            return None

        # Determine the two teams of the game
        t1, t2 = meta.yes_team, meta.no_team
        if (not t1 or not t2 or meta.is_draw) and meta.game:
            parts = re.split(r"\s+(?:vs\.?|at|@|v\.?)\s+", meta.game, flags=re.I)
            if len(parts) >= 2:
                t1, t2 = parts[0], parts[1]
        w1, w2 = soccer_words(t1), soccer_words(t2)
        if not w1 or not w2:
            return None

        hits: list[dict] = []
        for e in near:
            if (_soccer_same(w1, e["H"]) and _soccer_same(w2, e["A"])) or (
                _soccer_same(w1, e["A"]) and _soccer_same(w2, e["H"])
            ):
                hits.append(e)
        if len(hits) != 1:
            return None
        ev = hits[0]

        if meta.is_draw:
            return ev, 1
        wy = soccer_words(meta.yes_team)
        if not wy:
            return None
        in_h = _soccer_same(wy, ev["H"])
        in_a = _soccer_same(wy, ev["A"])
        if in_h and not in_a:
            return ev, 0
        if in_a and not in_h:
            return ev, 2
        return None

    def _fetch_two_way_summary(self, ev: dict, force: bool = False) -> tuple[str, dict[str, float] | None]:
        eid = ev["id"]
        now = time.time()
        if not force:
            with self._lock:
                c = self._summary_cache.get(eid)
            if c is not None:
                ttl = self.summary_ttl if c[2] is not None else min(600.0, self.summary_ttl)
                if now - c[0] < ttl:
                    return c[1], c[2]  # type: ignore[return-value]

        sm = _http_get_json(f"{ESPN_BASE}/{ev['sport']}/summary?event={eid}")
        if not sm:
            with self._lock:
                c = self._summary_cache.get(eid)
            return (c[1], c[2]) if c else ("none", None)  # type: ignore[return-value]

        s_comp = ((sm.get("header") or {}).get("competitions") or [{}])[0]
        s_aw = [x for x in (s_comp.get("competitors") or []) if x.get("homeAway") == "away"]
        s_hm = [x for x in (s_comp.get("competitors") or []) if x.get("homeAway") == "home"]
        s_aid = str(((s_aw[0].get("team") or {}).get("id") or "")) if s_aw else ev.get("A_id", "")
        s_hid = str(((s_hm[0].get("team") or {}).get("id") or "")) if s_hm else ev.get("H_id", "")

        by_id: dict[str, float] = {}
        src = "none"
        dk, dk_aid, dk_hid = parse_two_way_dk(sm.get("pickcenter"))
        if dk is not None:
            src = "dk"
            by_id["__away__"] = dk
            oa_id, oh_id = dk_aid or s_aid, dk_hid or s_hid
            if oa_id and oh_id:
                by_id[oa_id] = dk
                by_id[oh_id] = 1.0 - dk
                ev["dk_by_id"] = dict(by_id)
        else:
            pred = sm.get("predictor") or {}
            for side_k in ("awayTeam", "homeTeam"):
                t = pred.get(side_k) or {}
                tid, gp = str(t.get("id") or ""), t.get("gameProjection")
                if gp not in (None, ""):
                    try:
                        prob = float(gp) / 100.0
                    except (TypeError, ValueError):
                        continue
                    if 0.0 < prob < 1.0:
                        if tid:
                            by_id[tid] = prob
                        if side_k == "awayTeam":
                            by_id["__away__"] = prob
                        src = "pred"

        val = by_id if by_id else None
        with self._lock:
            self._summary_cache[eid] = (now, src, val)
            if len(self._summary_cache) > 5000:
                cutoff = now - 86400.0
                for k in [k for k, (t, _, _) in self._summary_cache.items() if t < cutoff]:
                    self._summary_cache.pop(k, None)
        return src, val

    def _fetch_soccer_summary(self, ev: dict, force: bool = False) -> list[float] | None:
        eid = ev["id"]
        now = time.time()
        if not force:
            with self._lock:
                c = self._summary_cache.get(eid)
            if c is not None:
                ttl = self.summary_ttl if c[2] is not None else min(600.0, self.summary_ttl)
                if now - c[0] < ttl:
                    return c[2]  # type: ignore[return-value]

        sm = _http_get_json(f"{ESPN_BASE}/soccer/all/summary?event={eid}")
        p3 = parse_three_way_dk(sm.get("pickcenter")) if sm else None
        if p3 is not None:
            ev["p3"] = p3
        with self._lock:
            self._summary_cache[eid] = (now, "dk" if p3 else "none", p3)
        return p3

    def _check_jump(self, market_key: str, prob_yes: float, now: float) -> bool:
        """Return True if prob_yes jumped >35c within 6h (possible ESPN glitch/inversion)."""
        with self._lock:
            prev = self._baseline.get(market_key)
            if prev is not None and (now - prev[0]) < 6 * 3600 and abs(prob_yes - prev[1]) > 0.35:
                return True
            if prev is None or abs(prob_yes - prev[1]) <= 0.35 or (now - prev[0]) >= 3600:
                self._baseline[market_key] = (now, prob_yes)
        return False

    def resolve_fair(
        self,
        meta: MarketMeta,
        allow_fetch_summary: bool = True,
        force_live: bool = False,
    ) -> FairQuote | None:
        """Resolve YES-side fair probability for a single MarketMeta."""
        if meta.league not in ANCHORED_LEAGUES:
            return None
        now = time.time()

        if meta.league in TWO_WAY_LEAGUES:
            m = self._match_two_way(meta)
            if m is None:
                return None
            ev, yes_is_home = m
            prob: float | None = None
            src = "none"
            if not force_live and ev.get("dk_by_id"):
                prob = _pick_by_team_id(ev, ev["dk_by_id"], yes_is_home)
                if prob is not None:
                    src = "dk"
            if prob is None and (allow_fetch_summary or force_live):
                src, by_id = self._fetch_two_way_summary(ev, force=force_live)
                prob = _pick_by_team_id(ev, by_id, yes_is_home)
            elif prob is None:
                # Cached summary lookup only (zero network I/O)
                with self._lock:
                    c = self._summary_cache.get(ev["id"])
                if c is not None and isinstance(c[2], dict):
                    src = c[1]
                    prob = _pick_by_team_id(ev, c[2], yes_is_home)
            if prob is None or not (0.001 <= prob <= 0.999):
                return None
            jumped = self._check_jump(meta.key, prob, now)
            return FairQuote(
                prob_yes=round(prob, 4),
                source=src,
                espn_event_id=ev["id"],
                espn_sport=ev["sport"],
                updated_ts=now,
                jump_blocked=jumped,
            )

        if meta.league in SOCCER_LEAGUES:
            m = self._match_soccer(meta)
            if m is None:
                return None
            ev, outcome_idx = m
            p3 = None if force_live else ev.get("p3")
            if p3 is None and (allow_fetch_summary or force_live):
                p3 = self._fetch_soccer_summary(ev, force=force_live)
            elif p3 is None:
                with self._lock:
                    c = self._summary_cache.get(ev["id"])
                if c is not None and isinstance(c[2], list):
                    p3 = c[2]
            if not p3 or len(p3) != 3:
                return None
            prob = p3[outcome_idx]
            if not (0.001 <= prob <= 0.999):
                return None
            jumped = self._check_jump(meta.key, prob, now)
            return FairQuote(
                prob_yes=round(prob, 4),
                source="dk",
                espn_event_id=ev["id"],
                espn_sport="soccer/all",
                updated_ts=now,
                jump_blocked=jumped,
            )

        return None

    def resolve_batch(self, metas: list[MarketMeta], allow_fetch_summary: bool = True) -> dict[str, FairQuote]:
        """Resolve fair values for many markets in parallel."""
        if not metas:
            return {}
        out: dict[str, FairQuote] = {}
        with cf.ThreadPoolExecutor(max_workers=self.max_workers) as ex:
            futs = {
                ex.submit(self.resolve_fair, m, allow_fetch_summary, False): m.key
                for m in metas
            }
            for f in cf.as_completed(futs):
                key = futs[f]
                try:
                    fq = f.result()
                    if fq is not None:
                        out[key] = fq
                except Exception:  # noqa: BLE001
                    continue
        return out

    def refresh_live(self, meta: MarketMeta) -> FairQuote | None:
        """Force live single-game ESPN/DraftKings refresh right before firing an aggressive TAKE."""
        return self.resolve_fair(meta, allow_fetch_summary=True, force_live=True)
