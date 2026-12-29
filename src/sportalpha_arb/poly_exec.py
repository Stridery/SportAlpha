"""Polymarket US execution adapter (stateless, authenticated REST + WS books)."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime

from . import poly_rest
from .clients import f2, parse_ts, poly_client, quote_val
from .exec_types import Book, OpenOrder, Position

_WS_BATCH, _WS_SUBS_PER_CONN = 100, 10


class PolyExec:
    venue = "poly"
    reserves_cash = False  # Poly US allows resting orders beyond cash balance; fills cancel others

    def __init__(self, ws_timeout: float = 20.0) -> None:
        self.cli = poly_client()
        self.ws_timeout = ws_timeout

    def get_buying_power(self) -> float:
        r = poly_rest.scall(lambda: self.cli.account.balances())
        bals = r.get("balances") if isinstance(r, dict) else r
        if not bals:
            return 0.0
        bp = f2(bals[0].get("buyingPower"))
        return bp if bp is not None else 0.0

    def get_open_orders(self) -> list[OpenOrder]:
        r = poly_rest.scall(lambda: self.cli.orders.list())
        raw = r.get("orders", r) if isinstance(r, dict) else r
        orders: list[OpenOrder] = []
        for o in raw or []:
            intent = o.get("intent") or ""
            side = {
                "ORDER_INTENT_BUY_LONG": "buy_yes",
                "ORDER_INTENT_BUY_SHORT": "buy_no",
                "ORDER_INTENT_SELL_LONG": "sell_yes",
                "ORDER_INTENT_SELL_SHORT": "sell_no",
            }.get(intent)
            if not side:
                continue
            rem = f2(o.get("leavesQuantity"))
            if rem is None:
                q = f2(o.get("quantity")) or 0.0
                c = f2(o.get("cumQuantity")) or 0.0
                rem = max(0.0, q - c)
            if rem <= 0:
                continue
            px = quote_val(o.get("price"))
            if px is None:
                continue
            filled = f2(o.get("cumQuantity")) or 0.0
            ind = o.get("manualOrderIndicator")
            is_bot = (ind != "MANUAL_ORDER_INDICATOR_MANUAL")
            orders.append(OpenOrder(
                order_id=o["id"],
                market_key=o["marketSlug"],
                side=side,
                price=px,
                remaining_qty=rem,
                filled_qty=filled,
                is_bot=is_bot,
            ))
        return orders

    def get_positions(self, open_orders: list[OpenOrder] | None = None) -> dict[str, Position]:
        positions: dict[str, Position] = {}
        cursor = None
        for _ in range(50):
            params: dict = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            r = poly_rest.scall(lambda p=params: self.cli.portfolio.positions(p))
            raw = (r.get("positions") or {}) if isinstance(r, dict) else {}
            for slug, p in raw.items():
                qty = f2(p.get("netPositionDecimal") or p.get("netPosition")) or 0.0
                if abs(qty) < 1e-6:
                    continue
                avail_raw = f2(p.get("qtyAvailableDecimal") or p.get("qtyAvailable"))
                avail = abs(avail_raw) if avail_raw is not None else abs(qty)
                avg_px = quote_val(p.get("avgPx") or p.get("costPerShare"))
                cost = quote_val(p.get("cost"))
                positions[slug] = Position(
                    market_key=slug,
                    qty=qty,
                    available_qty=avail,
                    avg_price=avg_px,
                    cost=cost,
                )
            cursor = r.get("nextCursor") if isinstance(r, dict) else None
            if not cursor or (isinstance(r, dict) and r.get("eof")):
                break
        return positions

    def get_books(self, slugs: list[str],
                  cached_last: dict[str, float | None] | None = None) -> dict[str, Book]:
        unique = sorted(set(slugs))
        if not unique:
            return {}
        snaps = asyncio.run(self._ws_snapshots(unique))
        books: dict[str, Book] = {}
        for slug, d in snaps.items():
            bids: list[tuple[float, float]] = []
            for x in d.get("bids") or []:
                px, qty = quote_val(x.get("px")), f2(x.get("qty"))
                if px is not None and qty is not None and qty > 0:
                    bids.append((px, qty))
            offers: list[tuple[float, float]] = []
            for x in d.get("offers") or []:
                px, qty = quote_val(x.get("px")), f2(x.get("qty"))
                if px is not None and qty is not None and qty > 0:
                    offers.append((px, qty))
            st = d.get("stats") or {}
            last = quote_val(st.get("lastTradePx")) or (cached_last or {}).get(slug)
            books[slug] = Book(bids=bids, offers=offers, last=last)
        return books

    async def _ws_snapshots(self, slugs: list[str]) -> dict[str, dict]:
        got: dict[str, dict] = {}
        per_conn = _WS_BATCH * _WS_SUBS_PER_CONN
        chunks = [slugs[i:i + per_conn] for i in range(0, len(slugs), per_conn)]
        done = asyncio.Event()

        def on_data(m):
            md = m.get("marketData") if isinstance(m, dict) else None
            slug = md.get("marketSlug") if isinstance(md, dict) else None
            if slug:
                got.setdefault(slug, md)

        async def one(chunk: list[str], n: int):
            ws = self.cli.ws.markets()
            closed = asyncio.Event()
            ws.on("market_data", on_data)
            ws.on("close", closed.set)
            await ws.connect()
            try:
                for i in range(0, len(chunk), _WS_BATCH):
                    await ws.subscribe_market_data(f"bot-{n}-{i}", chunk[i:i + _WS_BATCH])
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
        t0 = time.monotonic()
        while len(got) < len(slugs) and time.monotonic() - t0 < self.ws_timeout:
            if all(t.done() for t in tasks):
                break
            await asyncio.sleep(0.1)
        done.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        return got

    def get_kickoffs(self, slugs: list[str]) -> dict[str, datetime]:
        out: dict[str, datetime] = {}
        for slug in sorted(set(slugs)):
            try:
                r = poly_rest.scall(lambda s=slug: self.cli.markets.retrieve_by_slug(s))
                m = r.get("market", r) if isinstance(r, dict) else r
                # Never fall back to endDate (often +14 days after kickoff);
                # unknown kickoff returns missing -> fail-safe hands-off in decide_exit.
                ts = parse_ts(m.get("gameStartTime"))
                if ts is None and m.get("eventSlug"):
                    ev_slug = m["eventSlug"]
                    er = poly_rest.scall(lambda es=ev_slug: self.cli.events.list({"slug": [es], "limit": 1}))
                    evs = er.get("events", er) if isinstance(er, dict) else er
                    if evs:
                        ts = parse_ts(evs[0].get("startTime") or evs[0].get("gameStartTime"))
                if ts is not None:
                    out[slug] = ts
            except Exception:  # noqa: BLE001
                continue
        return out

    def place_buy_yes(self, slug: str, price: float, qty: float) -> str:
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "quantity": int(qty) if float(qty).is_integer() else round(qty, 4),
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def place_buy_no(self, slug: str, yes_ask_price: float, qty: float) -> str:
        """Buy NO at (1 - yes_ask_price) = rest an ask on the YES book."""
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{yes_ask_price:.2f}", "currency": "USD"},
            "quantity": int(qty) if float(qty).is_integer() else round(qty, 4),
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def modify_buy(self, order: OpenOrder, new_price: float, new_remaining_qty: float) -> None:
        q = int(new_remaining_qty) if float(new_remaining_qty).is_integer() else round(new_remaining_qty, 4)
        poly_rest.scall(lambda: self.cli.orders.modify(order.order_id, {
            "marketSlug": order.market_key,
            "price": {"value": f"{new_price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
        }))

    def cancel_order(self, order: OpenOrder) -> None:
        poly_rest.scall(lambda: self.cli.orders.cancel(order.order_id, {
            "marketSlug": order.market_key,
        }))

    def place_sell_yes(self, slug: str, price: float, qty: float) -> str:
        """Passive Maker take-profit: rest a Post-Only SELL_LONG order at YES price `price`."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_SELL_LONG",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def place_sell_no(self, slug: str, yes_bid_price: float, qty: float) -> str:
        """Passive Maker take-profit for NO position: rest a Post-Only SELL_SHORT at YES bid `yes_bid_price`."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_SELL_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{yes_bid_price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def modify_sell(self, order: OpenOrder, new_price: float, new_remaining_qty: float) -> None:
        q = int(new_remaining_qty) if float(new_remaining_qty).is_integer() else round(new_remaining_qty, 4)
        poly_rest.scall(lambda: self.cli.orders.modify(order.order_id, {
            "marketSlug": order.market_key,
            "price": {"value": f"{new_price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,
        }))

    def sell_yes_ioc(self, slug: str, price: float, qty: float) -> str:
        """Close LONG YES position immediately at YES bid `price`."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_SELL_LONG",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def sell_no_ioc(self, slug: str, yes_ask_price: float, qty: float) -> str:
        """Close SHORT (NO) position immediately by hitting YES ask `yes_ask_price`."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_SELL_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{yes_ask_price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def buy_yes_ioc(self, slug: str, price: float, qty: float) -> str:
        """Active TAKE: buy YES immediately via IOC up to `price`."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "participateDontInitiate": False,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""

    def buy_no_ioc(self, slug: str, yes_ask_price: float, qty: float) -> str:
        """Active TAKE: buy NO immediately via IOC (= hit YES bid down to `yes_ask_price`)."""
        q = int(qty) if float(qty).is_integer() else round(qty, 4)
        r = poly_rest.scall(lambda: self.cli.orders.create({
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{yes_ask_price:.2f}", "currency": "USD"},
            "quantity": q,
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "participateDontInitiate": False,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }))
        return (r or {}).get("id") or ""
