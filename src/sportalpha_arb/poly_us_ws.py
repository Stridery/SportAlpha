"""Polymarket US read-only market-data client (wraps the official SDK).

We target Polymarket US (api.polymarket.us) — the CFTC-regulated venue you'd
actually trade on — NOT international Polymarket. The US WS wire protocol is not
publicly documented; it's abstracted by the official `polymarket-us` SDK, so we
wrap that rather than hand-roll a brittle raw client.

Key facts (from the SDK source):
  - Markets WS path: /v1/ws/markets on wss://api.polymarket.us
  - The SDK ALWAYS signs the WS handshake with Ed25519, so even this read-only
    market feed needs a key_id + secret_key from a KYC'd Polymarket US account.
  - Subscribe by MARKET SLUG (one slug == one outcome; has eventSlug/outcome).
  - `market_data` (full book) gives bids/offers as [{px:{value,currency}, qty}],
    so we get best bid/ask AND their sizes (shares) — needed for hedge sizing.
    (lite gives only prices, no sizes.) Prices are USD in [0,1] == probability.

We stamp every callback with the shared process clock (clock.stamp), same as the
Kalshi client, keeping cross-venue timing comparable.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Callable, Optional

from .clock import stamp

log = logging.getLogger("poly_us_ws")


def _px(amount) -> Optional[float]:
    """Parse a Polymarket US Amount ({'value': '0.52', 'currency': 'USD'}) to prob [0,1]."""
    if amount is None:
        return None
    v = amount.get("value") if isinstance(amount, dict) else amount
    if v is None:
        return None
    f = float(v)
    return f / 100.0 if f > 1.0 else f  # tolerate cents if the venue ever sends them


def _qty(q) -> Optional[float]:
    return float(q) if q is not None else None


def _src_ts(tt) -> Optional[float]:
    """Venue timestamp -> epoch seconds. Accepts epoch-ms numbers OR ISO8601
    strings like '2026-07-21T17:18:13.140147554Z' (nanoseconds + Z). None on fail."""
    if tt is None:
        return None
    try:
        return float(tt) / 1000.0
    except (TypeError, ValueError):
        pass
    try:
        from datetime import datetime, timezone
        s = str(tt).replace("Z", "")
        if "." in s:  # trim fractional seconds to microseconds (fromisoformat max)
            head, frac = s.split(".", 1)
            s = f"{head}.{(frac + '000000')[:6]}"
        return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


class PolyUSClient:
    def __init__(self, key_id: str, secret_key: str, slugs: list[str],
                 on_top: Callable, api_base_url: str | None = None):
        self.key_id = key_id
        self.secret_key = secret_key
        self.slugs = slugs
        self.on_top = on_top          # (slug, bid, bid_size, ask, ask_size, recv_ts, mono_ns, src_ts)
        # SDK derives the WS URL from api_base_url (https->wss); dev vs prod switch.
        self.api_base_url = api_base_url
        self._stop = False

    async def run(self):
        from polymarket_us import PolymarketUS  # lazy: only needed when actually running

        backoff = 1.0
        while not self._stop:
            mws = None
            closed = asyncio.Event()
            try:
                kw = {"key_id": self.key_id, "secret_key": self.secret_key}
                if self.api_base_url:
                    kw["api_base_url"] = self.api_base_url
                client = PolymarketUS(**kw)
                mws = client.ws.markets()

                def _on_err(e):
                    self._on_error(e)
                    closed.set()   # error kills the SDK read loop -> trigger reconnect

                mws.on("market_data", self._on_full)
                mws.on("error", _on_err)
                mws.on("close", lambda: closed.set())
                await mws.connect()
                await mws.subscribe_market_data("md-1", self.slugs)
                backoff = 1.0
                log.info("poly-us connected; subscribed %d slugs", len(self.slugs))
                await closed.wait()
                if self._stop:
                    break
            except Exception as e:  # noqa: BLE001 - keep collector alive
                if self._stop:
                    break
                log.warning("poly-us ws error: %s; reconnecting in %.1fs", e, backoff)
            finally:
                if mws is not None:
                    with contextlib.suppress(Exception):
                        await mws.close()
            if not self._stop:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _on_full(self, msg: dict):
        # Never raise: an exception here would break the SDK message loop and
        # stall the whole Poly stream. Skip the message instead.
        try:
            recv_ts, mono_ns = stamp()
            p = msg.get("marketData", {}) or {}
            slug = p.get("marketSlug")
            if slug is None:
                return
            # bids/offers: [{"px": {"value","currency"}, "qty": "123"}, ...]
            # emit UNSORTED levels; the strategy sorts on demand only if gated in.
            def levels(raw):
                out = [(_px(l.get("px")), _qty(l.get("qty"))) for l in (raw or [])]
                return [(px, q) for px, q in out if px is not None and (q or 0) > 0]
            bids = levels(p.get("bids"))
            asks = levels(p.get("offers"))
            src_ts = _src_ts(p.get("transactTime"))
            self.on_top(slug, bids, asks, recv_ts, mono_ns, src_ts)
        except Exception as e:  # noqa: BLE001
            log.debug("poly _on_full skipped a message: %s", e)

    def _on_error(self, err):
        if not self._stop:
            log.warning("poly-us stream error: %s", err)

    def stop(self):
        self._stop = True
