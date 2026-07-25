"""Load the market pairing config (YAML) and venue credentials (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

import yaml
from dotenv import load_dotenv


@dataclass
class Pair:
    name: str
    outcome: str                # the single outcome BOTH legs must represent
    kalshi_market_ticker: str   # Kalshi market (YES = this outcome, unless kalshi_invert)
    poly_market_slug: str       # Polymarket US market (price = this outcome, unless poly_invert)
    # If a leg's raw price is the OTHER side, set its invert:true -> code uses
    # 1 - price so both legs end up as P(outcome).
    kalshi_invert: bool = False
    poly_invert: bool = False


@dataclass
class AppConfig:
    pairs: list[Pair]
    strategy_name: str = "hedge"
    max_cost: float = 0.95   # hedge: fire when the two legs together cost < this
    # hedge: fire only when the Kalshi (second/completion leg) hedgeable depth is
    # >= this multiple of the trade size, so the leg we complete after committing
    # the slow Poly first leg reliably fills.
    kalshi_depth_multiple: float = 3.0
    # hedge: minimum executable trade size (shares) to bother firing. Kills tiny
    # opportunities where a ratio alone is meaningless (3 sh vs 9 sh passes 3x but
    # is pointless). With the multiple above, this also floors the absolute Kalshi
    # cushion at min_shares * multiple.
    min_shares: float = 50.0


@dataclass
class KalshiCreds:
    env: str = "demo"                 # demo | prod
    access_key: Optional[str] = None
    private_key_pem: Optional[str] = None   # inline PEM pasted into .env (preferred)
    private_key_path: Optional[str] = None  # or a file path (fallback)

    @property
    def enabled(self) -> bool:
        has_key = bool(self.private_key_pem) or bool(
            self.private_key_path and os.path.exists(self.private_key_path))
        return bool(self.access_key and has_key)


# Polymarket US environments. The SDK derives the WS URL from api_base_url
# (https->wss), so pointing api_base_url at the dev node routes WS there too.
#   dev  = sandbox node (test safely before going live) — verified live, auth-gated
#   prod = real money (api.polymarket.us is the friendly alias of api.prod.*)
POLY_US_API_BASE = {
    "dev": "https://api.dev01.polymarketexchange.com",
    "prod": "https://api.polymarket.us",
}


@dataclass
class PolyUSCreds:
    # Polymarket US markets WS is signed by the official SDK, so read-only still
    # needs a key from a Polymarket US account (dev creds from polymarket.us/developer).
    key_id: Optional[str] = None
    secret_key: Optional[str] = None   # base64 Ed25519 secret key
    env: str = "dev"                   # dev | prod

    @property
    def enabled(self) -> bool:
        return bool(self.key_id and self.secret_key)

    @property
    def api_base_url(self) -> str:
        return POLY_US_API_BASE.get(self.env, POLY_US_API_BASE["dev"])


def load_config(path: str) -> AppConfig:
    with open(path) as f:
        raw = yaml.safe_load(f)
    strat = raw.get("strategy", {}) or {}
    pairs = [
        Pair(
            name=p["name"],
            outcome=p.get("outcome", p["name"]),
            kalshi_market_ticker=p["kalshi_market_ticker"],
            poly_market_slug=str(p["poly_market_slug"]),
            kalshi_invert=bool(p.get("kalshi_invert", False)),
            poly_invert=bool(p.get("poly_invert", False)),
        )
        for p in raw.get("pairs", [])
    ]
    return AppConfig(
        pairs=pairs,
        strategy_name=strat.get("name", "hedge"),
        max_cost=float(strat.get("max_cost", 0.95)),
        kalshi_depth_multiple=float(strat.get("kalshi_depth_multiple", 3.0)),
        min_shares=float(strat.get("min_shares", 50.0)),
    )


def load_kalshi_creds() -> KalshiCreds:
    load_dotenv()
    return KalshiCreds(
        env=os.getenv("KALSHI_ENV", "demo"),
        access_key=os.getenv("KALSHI_ACCESS_KEY") or None,
        private_key_pem=os.getenv("KALSHI_PRIVATE_KEY") or None,
        private_key_path=os.getenv("KALSHI_PRIVATE_KEY_PATH") or None,
    )


def load_poly_creds() -> PolyUSCreds:
    load_dotenv()
    return PolyUSCreds(
        key_id=os.getenv("POLYMARKET_KEY_ID") or None,
        secret_key=os.getenv("POLYMARKET_SECRET_KEY") or None,
        env=os.getenv("POLYMARKET_ENV", "dev"),
    )
