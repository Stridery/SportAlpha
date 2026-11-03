"""One-line venue setup for the read-only scanner scripts (new_markets, soccer_fair):
Kalshi REST throttled + signed when creds exist, and a Polymarket US SDK client."""
from __future__ import annotations

from datetime import datetime, timezone

from . import kalshi_rest
from .config import load_kalshi_creds, load_poly_creds
from .kalshi_auth import resolve_private_key

KALSHI_API = "/trade-api/v2"


def init_kalshi() -> None:
    kc = load_kalshi_creds()
    if kc.enabled:
        # signed calls get the per-account limit (basic tier ~20 reads/s)
        kalshi_rest.configure(kc.access_key,
                              resolve_private_key(kc.private_key_pem, kc.private_key_path),
                              env=kc.env, min_interval=0.07)
    else:
        kalshi_rest.configure(env=kc.env)


def kget(path: str, query: str = ""):
    """GET {KALSHI_API}{path} via the shared throttled client."""
    return kalshi_rest.get_json(f"{KALSHI_API}{path}", query)


def poly_client():
    from polymarket_us import PolymarketUS
    pc = load_poly_creds()
    return PolymarketUS(key_id=pc.key_id, secret_key=pc.secret_key, api_base_url=pc.api_base_url)


def parse_ts(s):
    """ISO-8601 (with Z / fractional secs) -> aware datetime, or None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def f2(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def quote_val(q):
    """Poly quote field ({'value': '0.71', ...} or bare) -> float or None."""
    return f2(q.get("value") if isinstance(q, dict) else q)
