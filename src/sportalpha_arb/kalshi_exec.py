"""Kalshi V2 execution adapter (stateless, authenticated REST)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from urllib.parse import quote

from .clients import f2, init_kalshi, kdelete, kget, kpost, parse_ts
from .exec_types import Book, OpenOrder, Position

BOT_CID_PREFIX = "sa-"
# Kalshi occurrence_datetime is ≈ expected game end (~2.5h after kickoff).
KALSHI_END_OFFSET = timedelta(hours=2.5)


def kalshi_kickoff(event_time: datetime | None) -> datetime | None:
    return None if event_time is None else event_time - KALSHI_END_OFFSET


class KalshiExec:
    venue = "kalshi"
    reserves_cash = True   # Kalshi locks cash immediately on resting limit buys

    def __init__(self) -> None:
        init_kalshi()

    def get_buying_power(self) -> float:
        d = kget("/portfolio/balance", require_auth=True)
        bd = f2(d.get("balance_dollars"))
        if bd is not None:
            return bd
        bc = f2(d.get("balance"))
        return (bc / 100.0) if bc is not None else 0.0

    def get_open_orders(self) -> list[OpenOrder]:
        orders: list[OpenOrder] = []
        cursor = ""
        for _ in range(50):
            q = "status=resting&limit=200" + (f"&cursor={quote(cursor, safe='')}" if cursor else "")
            d = kget("/portfolio/orders", q, require_auth=True)
            for o in d.get("orders") or []:
                rem = f2(o.get("remaining_count_fp"))
                if rem is None:
                    rem = f2(o.get("remaining_count")) or 0.0
                if rem <= 0:
                    continue
                filled = f2(o.get("fill_count_fp"))
                if filled is None:
                    filled = f2(o.get("fill_count")) or 0.0
                # Normalize to YES side
                book_side = (o.get("book_side") or "").lower()
                action = (o.get("action") or "").lower()
                side_raw = (o.get("side") or "").lower()
                if book_side == "bid" or (action == "buy" and side_raw == "yes"):
                    side = "buy"
                elif book_side == "ask" or (action == "sell" and side_raw == "yes"):
                    side = "sell"
                else:
                    continue
                px = f2(o.get("yes_price_dollars"))
                if px is None:
                    no_px = f2(o.get("no_price_dollars"))
                    if no_px is not None:
                        px = round(1.0 - no_px, 4)
                if px is None:
                    c = f2(o.get("yes_price"))
                    px = (c / 100.0) if c is not None else 0.0
                cid = o.get("client_order_id") or ""
                orders.append(OpenOrder(
                    order_id=o["order_id"],
                    market_key=o["ticker"],
                    side=side,
                    price=px,
                    remaining_qty=rem,
                    filled_qty=filled,
                    is_bot=cid.startswith(BOT_CID_PREFIX),
                ))
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        return orders

    def get_positions(self, open_orders: list[OpenOrder] | None = None) -> dict[str, Position]:
        sell_locked: dict[str, float] = {}
        for o in open_orders or []:
            if o.side == "sell":
                sell_locked[o.market_key] = sell_locked.get(o.market_key, 0.0) + o.remaining_qty

        positions: dict[str, Position] = {}
        cursor = ""
        for _ in range(50):
            q = "limit=200" + (f"&cursor={quote(cursor, safe='')}" if cursor else "")
            d = kget("/portfolio/positions", q, require_auth=True)
            for p in d.get("market_positions") or []:
                qty = f2(p.get("position_fp"))
                if qty is None:
                    qty = f2(p.get("position")) or 0.0
                if abs(qty) < 1e-6:
                    continue
                tk = p["ticker"]
                avail = max(0.0, qty - sell_locked.get(tk, 0.0)) if qty > 0 else 0.0
                cost = f2(p.get("market_exposure_dollars"))
                avg = (cost / abs(qty)) if (cost is not None and abs(qty) > 0) else None
                positions[tk] = Position(
                    market_key=tk,
                    qty=qty,
                    available_qty=avail,
                    avg_price=avg,
                    cost=cost,
                )
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        return positions

    def get_books(self, tickers: list[str],
                  cached_last: dict[str, float | None] | None = None) -> dict[str, Book]:
        books: dict[str, Book] = {}
        cached_last = cached_last or {}
        for tk in sorted(set(tickers)):
            try:
                d = kget(f"/markets/{tk}/orderbook")
                ob = d.get("orderbook_fp") or d.get("orderbook") or {}
                bids: list[tuple[float, float]] = []
                for px_s, qty_s in ob.get("yes_dollars") or []:
                    px, qty = f2(px_s), f2(qty_s)
                    if px is not None and qty is not None and qty > 0:
                        bids.append((px, qty))
                offers: list[tuple[float, float]] = []
                for px_s, qty_s in ob.get("no_dollars") or []:
                    no_px, qty = f2(px_s), f2(qty_s)
                    if no_px is not None and qty is not None and qty > 0:
                        offers.append((round(1.0 - no_px, 4), qty))
                last = cached_last.get(tk)
                if last is None:
                    md = kget(f"/markets/{tk}").get("market") or {}
                    last = f2(md.get("last_price_dollars")) or None
                books[tk] = Book(bids=bids, offers=offers, last=last)
            except Exception:  # noqa: BLE001
                continue
        return books

    def get_kickoffs(self, tickers: list[str]) -> dict[str, datetime]:
        out: dict[str, datetime] = {}
        for tk in sorted(set(tickers)):
            try:
                md = kget(f"/markets/{tk}").get("market") or {}
                et = parse_ts(md.get("occurrence_datetime")) or parse_ts(md.get("expected_expiration_time"))
                ko = kalshi_kickoff(et)
                if ko is not None:
                    out[tk] = ko
            except Exception:  # noqa: BLE001
                continue
        return out

    def place_buy(self, ticker: str, price: float, qty: float) -> str:
        cid = f"{BOT_CID_PREFIX}{uuid.uuid4().hex[:12]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "bid",
            "count": f"{qty:.2f}",
            "price": f"{price:.4f}",
            "time_in_force": "good_till_canceled",
            "post_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return (r.get("order") or r).get("order_id") or cid

    def modify_buy(self, order: OpenOrder, new_price: float, new_remaining_qty: float) -> None:
        total_count = order.filled_qty + new_remaining_qty
        kpost(f"/portfolio/events/orders/{order.order_id}/amend", {
            "ticker": order.market_key,
            "side": "bid",
            "count": f"{total_count:.2f}",
            "price": f"{new_price:.4f}",
        })

    def cancel_order(self, order: OpenOrder) -> None:
        kdelete(f"/portfolio/events/orders/{order.order_id}")

    def sell_ioc(self, ticker: str, price: float, qty: float) -> str:
        cid = f"{BOT_CID_PREFIX}{uuid.uuid4().hex[:12]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "ask",
            "count": f"{qty:.2f}",
            "price": f"{price:.4f}",
            "time_in_force": "immediate_or_cancel",
            "reduce_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return (r.get("order") or r).get("order_id") or cid
