"""Throttled, retrying, optionally-signed GET for Kalshi's REST endpoints.

Every Kalshi read the scanners make goes through here. Anonymous public REST shares
a low rate limit, so we:
  - throttle our own calls (a process-wide minimum interval),
  - retry on 429 / 5xx with exponential backoff,
  - optionally SIGN with our API key for the higher per-account limit, falling back
    to anonymous if a signed call is rejected (public endpoints work either way).

`configure()` is called once at startup (clients.init_kalshi); callers then use
`get_json()`, which is synchronous and thread-safe (the throttle state is shared).
"""
from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request

from .kalshi_auth import rest_headers

_HOSTS = {"prod": "https://api.elections.kalshi.com", "demo": "https://demo-api.kalshi.co"}

_lock = threading.Lock()
_host = _HOSTS["prod"]
_min_interval = 0.2       # <= ~5 req/s from our side (stays under the public limit)
_last = 0.0
_creds = None             # (access_key, private_key) to sign with, or None (anonymous)


def configure(access_key=None, private_key=None, env=None, min_interval=None):
    """Set signing creds (optional), the host by env, and the throttle interval."""
    global _creds, _host, _min_interval
    if access_key and private_key:
        _creds = (access_key, private_key)
    if env:
        _host = _HOSTS.get(env, _HOSTS["prod"])
    if min_interval is not None:
        _min_interval = float(min_interval)


def _throttle():
    global _last
    with _lock:
        wait = _min_interval - (time.monotonic() - _last)
        if wait > 0:
            time.sleep(wait)
        _last = time.monotonic()


def request_json(method: str, path: str, query: str = "", body: dict | None = None,
                 retries: int = 4, require_auth: bool = False):
    """Send a throttled, signed JSON request to Kalshi REST API.
    `path` is the full URL path (e.g. '/trade-api/v2/markets'); it is what gets signed."""
    url = f"{_host}{path}" + (f"?{query}" if query else "")
    signed = _creds is not None
    if require_auth and not signed:
        raise RuntimeError("kalshi_rest: API credentials required for authenticated endpoint")
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    is_get = method.upper() == "GET"
    backoff = 0.5
    for attempt in range(retries + 1):
        _throttle()
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        if signed:
            try:
                headers.update(rest_headers(_creds[0], _creds[1], method.upper(), path))
            except Exception:      # noqa: BLE001
                if require_auth:
                    raise
                signed = False
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method=method.upper())
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and signed and not require_auth:
                signed = False     # signature rejected -> retry anonymous (public ok)
                continue
            if (e.code == 429 or (is_get and 500 <= e.code < 600)) and attempt < retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 8.0)
                continue
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", "ignore")[:300]
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"Kalshi {method} {path} HTTP {e.code}: {err_body or e.reason}") from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException):
            if is_get and attempt < retries:
                time.sleep(backoff)
                backoff = min(backoff * 2, 8.0)
                continue
            raise
    raise RuntimeError("kalshi_rest: retries exhausted")   # unreachable


def get_json(path: str, query: str = "", retries: int = 4):
    """GET {host}{path}?{query} and return parsed JSON."""
    return request_json("GET", path, query=query, retries=retries)
