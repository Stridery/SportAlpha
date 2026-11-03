"""Throttle + retry wrapper for Poly US REST calls made through the SDK.

Poly's REST shares a low rate limit; paging through events / markets quickly
trips 429. `scall` paces the START of calls to a min interval and retries
RateLimitError (429) with backoff. Poly signs its own requests via the SDK, so
there's no auth to add here (unlike kalshi_rest)."""
from __future__ import annotations

import threading
import time

from polymarket_us.errors import RateLimitError

_MIN_INTERVAL = 0.15        # >= ~6 Poly REST/s from our side
_sync_lock = threading.Lock()
_sync_next = 0.0


def scall(fn, retries: int = 4):
    """Call a sync Poly REST fn, paced and retried on 429."""
    global _sync_next
    backoff = 0.5
    for attempt in range(retries + 1):
        with _sync_lock:
            wait = _sync_next - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _sync_next = time.monotonic() + _MIN_INTERVAL
        try:
            return fn()
        except RateLimitError:
            if attempt >= retries:
                raise
            time.sleep(backoff)
            backoff = min(backoff * 2, 8.0)
