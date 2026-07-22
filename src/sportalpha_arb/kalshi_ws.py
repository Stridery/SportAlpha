"""Kalshi read-only market-data WebSocket client.

Subscribes to `orderbook_delta` (authoritative top-of-book) and `ticker`
(cross-check) for the configured market tickers, reconstructs top-of-book, and
emits normalized BookTop events.

WIRE-FORMAT NOTE (verify against live WS messages if prices look wrong):
  - orderbook_snapshot msg: {market_ticker, yes:[[price,size],...], no:[[price,size],...]}
  - orderbook_delta    msg: {market_ticker, price, delta, side:"yes"|"no"}
  - prices are integer CENTS (1..99). _to_prob() also tolerates dollar floats.
Kalshi YES ask is derived from the NO bids: yes_ask = 100 - best_no_bid.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import Callable

import websockets

from .clock import stamp
from .kalshi_auth import ws_headers

log = logging.getLogger("kalshi_ws")

PROD_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
DEMO_URL = "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"


_EPS = 1e-6  # sizes at/below this are treated as no liquidity (phantom/dust levels)


def _to_prob(price) -> float:
    """Normalize a Kalshi price to probability [0,1]. Cents (>1) -> /100; dollars kept."""
    p = float(price)
    return p / 100.0 if p > 1.0 else p


class _Book:
    """Per-ticker order book kept as {price_cents: size} for yes and no sides."""
    def __init__(self):
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}

    def snapshot(self, yes, no):
        # keep only levels with real size (>0); a 0-size level is not liquidity
        self.yes = {float(p): float(s) for p, s in (yes or [])
                    if p is not None and s is not None and float(s) > 0}
        self.no = {float(p): float(s) for p, s in (no or [])
                   if p is not None and s is not None and float(s) > 0}

    def delta(self, price, delta, side):
        if price is None or delta is None:
            return
        book = self.yes if side == "yes" else self.no
        price = float(price)
        book[price] = book.get(price, 0.0) + float(delta)
        if book[price] <= 0:
            book.pop(price, None)

    def levels(self) -> tuple:
        # Full outcome (YES) book in prob space (UNSORTED), 0/dust levels dropped:
        #   bids = YES bids;  asks = derived from NO bids (buy YES @ 1-no_price,
        #   size = that NO bid's size). Strategy sorts on demand only if gated in.
        bids = [(_to_prob(p), s) for p, s in self.yes.items() if s > _EPS]
        asks = [(1.0 - _to_prob(p), s) for p, s in self.no.items() if s > _EPS]
        return bids, asks


class KalshiClient:
    def __init__(self, env: str, access_key: str, private_key, tickers: list[str],
                 on_top: Callable):
        self.url = DEMO_URL if env == "demo" else PROD_URL
        self.access_key = access_key
        self.private_key = private_key
        self.tickers = tickers
        self.on_top = on_top          # (ticker, bid, ask, recv_ts, mono_ns) -> None
        self.books: dict[str, _Book] = {t: _Book() for t in tickers}
        self._stop = False
        self._msg_id = 0
        self._seq: dict = {}   # sid -> last seq; gap => book desynced -> resync

    @staticmethod
    def _connect_kwargs(headers: dict) -> dict:
        # websockets renamed extra_headers -> additional_headers in v13.
        params = inspect.signature(websockets.connect).parameters
        key = "additional_headers" if "additional_headers" in params else "extra_headers"
        return {key: headers, "ping_interval": 10, "ping_timeout": 10, "max_size": None}

    async def run(self):
        backoff = 1.0
        while not self._stop:
            try:
                headers = ws_headers(self.access_key, self.private_key)
                async with websockets.connect(self.url, **self._connect_kwargs(headers)) as ws:
                    self._seq.clear()  # fresh subscription => fresh seq stream
                    await self._subscribe(ws)
                    backoff = 1.0
                    log.info("kalshi connected; subscribed %d tickers", len(self.tickers))
                    async for raw in ws:
                        self._handle(raw)
            except Exception as e:  # noqa: BLE001 - keep the collector alive
                if self._stop:
                    break
                log.warning("kalshi ws error: %s; reconnecting in %.1fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _subscribe(self, ws):
        # orderbook_delta only: it carries sizes (ticker channel doesn't).
        self._msg_id += 1
        await ws.send(json.dumps({
            "id": self._msg_id,
            "cmd": "subscribe",
            "params": {"channels": ["orderbook_delta"], "market_tickers": self.tickers},
        }))

    def _handle(self, raw: str):
        recv_ts, mono_ns = stamp()
        try:
            obj = json.loads(raw)
        except Exception:
            return

        mtype = obj.get("type")
        msg = obj.get("msg", {}) or {}
        ticker = msg.get("market_ticker")
        if ticker not in self.books:
            return

        # seq continuity: snapshot (re)sets the stream; every delta must be +1.
        # A gap means we missed a message -> book is stale (can show bid>ask) ->
        # reconnect for a fresh snapshot.
        sid, seq = obj.get("sid"), obj.get("seq")
        book = self.books[ticker]
        if mtype == "orderbook_snapshot":
            if sid is not None:
                self._seq[sid] = seq
            # field names: live uses *_dollars_fp; older/demo may use bare yes/no
            book.snapshot(msg.get("yes_dollars_fp") or msg.get("yes"),
                          msg.get("no_dollars_fp") or msg.get("no"))
        elif mtype == "orderbook_delta":
            if sid is not None and seq is not None:
                last = self._seq.get(sid)
                if last is not None and seq != last + 1:
                    raise ConnectionError(
                        f"kalshi orderbook seq gap (sid={sid}: got {seq}, expected {last + 1})")
                self._seq[sid] = seq
            price = msg.get("price_dollars")
            price = price if price is not None else msg.get("price")
            delta = msg.get("delta_fp")
            delta = delta if delta is not None else msg.get("delta")
            book.delta(price, delta, msg.get("side"))
        else:
            return

        bids, asks = book.levels()
        self.on_top(ticker, bids, asks, recv_ts, mono_ns)

    def stop(self):
        self._stop = True
