"""Load venue credentials from .env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv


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


# Polymarket US environments.
#   dev  = sandbox node (test safely before going live) — auth-gated
#   prod = real money (api.polymarket.us is the friendly alias of api.prod.*)
POLY_US_API_BASE = {
    "dev": "https://api.dev01.polymarketexchange.com",
    "prod": "https://api.polymarket.us",
}


@dataclass
class PolyUSCreds:
    # The Polymarket US SDK signs every request, so even read-only market data
    # needs a key from a Polymarket US account.
    key_id: Optional[str] = None
    secret_key: Optional[str] = None   # base64 Ed25519 secret key
    env: str = "dev"                   # dev | prod

    @property
    def enabled(self) -> bool:
        return bool(self.key_id and self.secret_key)

    @property
    def api_base_url(self) -> str:
        return POLY_US_API_BASE.get(self.env, POLY_US_API_BASE["dev"])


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
