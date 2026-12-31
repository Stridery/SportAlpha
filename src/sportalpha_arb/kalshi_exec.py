"""Kalshi V2 execution adapter (stateless, authenticated REST)."""
from __future__ import annotations

import concurrent.futures as cf
import uuid
from datetime import datetime, timedelta
from urllib.parse import quote

from .clients import f2, init_kalshi, kdelete, kget, kpost, parse_ts
from .exec_types import Book, OpenOrder, Position, taker_fee

BOT_CID_PREFIX = "sa-"
BOT_CID_YES = "sa-y-"
BOT_CID_NO = "sa-n-"
BOT_CID_SELL_YES = "sa-sy-"
BOT_CID_SELL_NO = "sa-sn-"
# Kalshi occurrence_datetime / expected_expiration_time is exact kickoff + 3h
# (verified across NBA, CBB, NFL, CFB, EPL; close_time is exact kickoff + 48h).
KALSHI_END_OFFSET = timedelta(hours=3)


def kalshi_kickoff(event_time: datetime | None) -> datetime | None:
    return None if event_time is None else event_time - KALSHI_END_OFFSET


class KalshiExec:
    venue = "kalshi"
    reserves_cash = True   # Kalshi locks cash immediately on resting limit buys

    def __init__(self) -> None:
        init_kalshi()
        self._shard_balances: dict[int, float] = {}
        self._ticker_shard: dict[str, int] = {}

    def get_buying_power(self) -> float:
        d = kget("/portfolio/balance", require_auth=True)
        breakdown = d.get("balance_breakdown") or []
        if breakdown:
            sb: dict[int, float] = {}
            for item in breakdown:
                idx = item.get("exchange_index")
                bal = f2(item.get("balance"))
                if idx is not None and bal is not None:
                    sb[int(idx)] = bal
            if sb:
                self._shard_balances = sb
        bd = f2(d.get("balance_dollars"))
        if bd is not None:
            return bd
        bc = f2(d.get("balance"))
        return (bc / 100.0) if bc is not None else 0.0

    def _get_market_shard(self, ticker: str) -> int:
        if ticker in self._ticker_shard:
            return self._ticker_shard[ticker]
        try:
            md = kget(f"/markets/{ticker}").get("market") or {}
            idx = md.get("exchange_index")
            shard = int(idx) if idx is not None else 0
            self._ticker_shard[ticker] = shard
            return shard
        except Exception:  # noqa: BLE001
            return 0

    def _ensure_shard_balance(self, ticker: str, needed_usd: float) -> int:
        """Ensure the market's exchange shard holds at least `needed_usd`.
        Automatically transfers cash from other shards via Kalshi's intra-exchange
        transfer endpoint (unit: centicents, $1 = 10,000)."""
        dest = self._get_market_shard(ticker)
        if needed_usd <= 0:
            return dest
        if not self._shard_balances:
            self.get_buying_power()
        cur = self._shard_balances.get(dest, 0.0)
        if cur >= needed_usd + 0.05:
            return dest

        # Re-read live shard balances once before moving funds
        self.get_buying_power()
        cur = self._shard_balances.get(dest, 0.0)
        if cur >= needed_usd + 0.05:
            return dest

        # Keep a $25 working float on active shards (capped by donor cash) so one $5 fill
        # doesn't wipe out all other resting orders on the same shard.
        target = max(needed_usd + 0.50, 25.0)
        shortfall = target - cur
        donors = sorted(
            ((s, b) for s, b in self._shard_balances.items() if s != dest and b >= 0.01),
            key=lambda kv: -kv[1],
        )
        for src, avail in donors:
            if shortfall <= 1e-4:
                break
            move = min(avail, shortfall)
            # Round down to integer centicents ($1 = 10,000 centicents) so we never exceed avail
            amt_cc = int(move * 10000)
            if amt_cc < 100:  # < $0.01
                continue
            kpost("/portfolio/intra_exchange_instance_transfer", {
                "amount": amt_cc,
                "client_transfer_id": str(uuid.uuid4()),
                "source": "event_contract",
                "destination": "event_contract",
                "source_exchange_shard": src,
                "destination_exchange_shard": dest,
                "source_subaccount": 0,
                "destination_subaccount": 0,
            })
            moved_usd = amt_cc / 10000.0
            self._shard_balances[src] = max(0.0, self._shard_balances.get(src, 0.0) - moved_usd)
            self._shard_balances[dest] = self._shard_balances.get(dest, 0.0) + moved_usd
            shortfall -= moved_usd
        return dest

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
                cid = o.get("client_order_id") or ""
                is_bot = cid.startswith(BOT_CID_PREFIX)
                # Normalize to unified 4-side model (price always YES-anchored)
                book_side = (o.get("book_side") or "").lower()
                action = (o.get("action") or "").lower()
                side_raw = (o.get("side") or "").lower()
                if cid.startswith(BOT_CID_SELL_YES):
                    side = "sell_yes"
                elif cid.startswith(BOT_CID_SELL_NO):
                    side = "sell_no"
                elif cid.startswith(BOT_CID_YES):
                    side = "buy_yes"
                elif cid.startswith(BOT_CID_NO):
                    side = "buy_no"
                elif book_side == "bid" or (action == "buy" and side_raw == "yes"):
                    side = "buy_yes"
                elif book_side == "ask" or (action == "sell" and side_raw == "yes"):
                    side = "sell_yes" if (action == "sell" and side_raw == "yes") else "buy_no"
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
                orders.append(OpenOrder(
                    order_id=o["order_id"],
                    market_key=o["ticker"],
                    side=side,
                    price=px,
                    remaining_qty=rem,
                    filled_qty=filled,
                    is_bot=is_bot,
                ))
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        return orders

    def get_positions(self, open_orders: list[OpenOrder] | None = None) -> dict[str, Position]:
        sell_yes_locked: dict[str, float] = {}
        sell_no_locked: dict[str, float] = {}
        for o in open_orders or []:
            if o.side == "sell_yes":
                sell_yes_locked[o.market_key] = sell_yes_locked.get(o.market_key, 0.0) + o.remaining_qty
            elif o.side == "sell_no":
                sell_no_locked[o.market_key] = sell_no_locked.get(o.market_key, 0.0) + o.remaining_qty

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
                if qty > 0:
                    avail = max(0.0, qty - sell_yes_locked.get(tk, 0.0))
                else:
                    avail = max(0.0, abs(qty) - sell_no_locked.get(tk, 0.0))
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
        unique = sorted(set(tickers))
        if not unique:
            return {}
        cached_last = cached_last or {}

        def _fetch_one(tk: str) -> tuple[str, Book | None]:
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
                return tk, Book(bids=bids, offers=offers, last=last)
            except Exception:  # noqa: BLE001
                return tk, None

        books: dict[str, Book] = {}
        with cf.ThreadPoolExecutor(max_workers=min(6, len(unique))) as ex:
            for tk, bk in ex.map(_fetch_one, unique):
                if bk is not None:
                    books[tk] = bk
        return books

    def get_kickoffs(self, tickers: list[str]) -> dict[str, datetime]:
        out: dict[str, datetime] = {}
        for tk in sorted(set(tickers)):
            try:
                md = kget(f"/markets/{tk}").get("market") or {}
                idx = md.get("exchange_index")
                if idx is not None:
                    self._ticker_shard[tk] = int(idx)
                et = parse_ts(md.get("occurrence_datetime")) or parse_ts(md.get("expected_expiration_time"))
                ko = kalshi_kickoff(et)
                if ko is not None:
                    out[tk] = ko
            except Exception:  # noqa: BLE001
                continue
        return out

    def place_buy_yes(self, ticker: str, price: float, qty: float) -> str:
        cost = price * qty
        shard = self._ensure_shard_balance(ticker, cost)
        cid = f"{BOT_CID_YES}{uuid.uuid4().hex[:12]}"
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
        self._shard_balances[shard] = max(0.0, self._shard_balances.get(shard, 0.0) - cost)
        return (r.get("order") or r).get("order_id") or cid

    def place_buy_no(self, ticker: str, yes_ask_price: float, qty: float) -> str:
        """Buy NO at (1 - yes_ask_price) = rest an ask on the YES book."""
        cost = (1.0 - yes_ask_price) * qty
        shard = self._ensure_shard_balance(ticker, cost)
        cid = f"{BOT_CID_NO}{uuid.uuid4().hex[:12]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "ask",
            "count": f"{qty:.2f}",
            "price": f"{yes_ask_price:.4f}",
            "time_in_force": "good_till_canceled",
            "post_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        self._shard_balances[shard] = max(0.0, self._shard_balances.get(shard, 0.0) - cost)
        return (r.get("order") or r).get("order_id") or cid

    def modify_buy(self, order: OpenOrder, new_price: float, new_remaining_qty: float) -> None:
        if order.side == "buy_yes":
            old_cost = order.price * order.remaining_qty
            new_cost = new_price * new_remaining_qty
        else:
            old_cost = (1.0 - order.price) * order.remaining_qty
            new_cost = (1.0 - new_price) * new_remaining_qty
        delta = max(0.0, new_cost - old_cost)
        shard = self._ensure_shard_balance(order.market_key, delta) if delta > 0.01 else self._get_market_shard(order.market_key)
        total_count = order.filled_qty + new_remaining_qty
        book_side = "bid" if order.side == "buy_yes" else "ask"
        kpost(f"/portfolio/events/orders/{order.order_id}/amend", {
            "ticker": order.market_key,
            "side": book_side,
            "count": f"{total_count:.2f}",
            "price": f"{new_price:.4f}",
        })
        if delta > 0:
            self._shard_balances[shard] = max(0.0, self._shard_balances.get(shard, 0.0) - delta)

    def cancel_order(self, order: OpenOrder) -> None:
        # Must pass market_ticker so Kalshi V2 auto-routes cancel to the order's exchange shard
        # (without it, DELETE routes to shard 0 and returns 404 for shard 1/2/3 orders!).
        kdelete(
            f"/portfolio/events/orders/{order.order_id}",
            f"market_ticker={quote(order.market_key, safe='')}",
        )

    def place_sell_yes(self, ticker: str, price: float, qty: float) -> str:
        """Passive Maker take-profit: rest a Post-Only reduce-only YES ask at `price`."""
        cid = f"{BOT_CID_SELL_YES}{uuid.uuid4().hex[:10]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "ask",
            "count": f"{qty:.2f}",
            "price": f"{price:.4f}",
            "time_in_force": "good_till_canceled",
            "post_only": True,
            "reduce_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return (r.get("order") or r).get("order_id") or cid

    def place_sell_no(self, ticker: str, yes_bid_price: float, qty: float) -> str:
        """Passive Maker take-profit for NO position: rest a Post-Only reduce-only YES bid at `yes_bid_price`."""
        cid = f"{BOT_CID_SELL_NO}{uuid.uuid4().hex[:10]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "bid",
            "count": f"{qty:.2f}",
            "price": f"{yes_bid_price:.4f}",
            "time_in_force": "good_till_canceled",
            "post_only": True,
            "reduce_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return (r.get("order") or r).get("order_id") or cid

    def modify_sell(self, order: OpenOrder, new_price: float, new_remaining_qty: float) -> None:
        total_count = order.filled_qty + new_remaining_qty
        book_side = "ask" if order.side == "sell_yes" else "bid"
        kpost(f"/portfolio/events/orders/{order.order_id}/amend", {
            "ticker": order.market_key,
            "side": book_side,
            "count": f"{total_count:.2f}",
            "price": f"{new_price:.4f}",
        })

    def sell_yes_ioc(self, ticker: str, price: float, qty: float) -> str:
        """Close LONG YES position immediately at YES bid `price`."""
        cid = f"{BOT_CID_PREFIX}sy-{uuid.uuid4().hex[:10]}"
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

    def sell_no_ioc(self, ticker: str, yes_ask_price: float, qty: float) -> str:
        """Close SHORT (NO) position immediately by hitting YES ask `yes_ask_price`."""
        cid = f"{BOT_CID_PREFIX}sn-{uuid.uuid4().hex[:10]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "bid",
            "count": f"{qty:.2f}",
            "price": f"{yes_ask_price:.4f}",
            "time_in_force": "immediate_or_cancel",
            "reduce_only": True,
            "self_trade_prevention_type": "taker_at_cross",
        })
        return (r.get("order") or r).get("order_id") or cid

    def buy_yes_ioc(self, ticker: str, price: float, qty: float) -> str:
        """Active TAKE: buy YES immediately via IOC up to `price`."""
        cost = (price + taker_fee(price)) * qty
        shard = self._ensure_shard_balance(ticker, cost)
        cid = f"{BOT_CID_YES}tk-{uuid.uuid4().hex[:10]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "bid",
            "count": f"{qty:.2f}",
            "price": f"{price:.4f}",
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
        })
        self._shard_balances[shard] = max(0.0, self._shard_balances.get(shard, 0.0) - cost)
        return (r.get("order") or r).get("order_id") or cid

    def buy_no_ioc(self, ticker: str, yes_ask_price: float, qty: float) -> str:
        """Active TAKE: buy NO immediately via IOC (= sell YES down to `yes_ask_price`)."""
        no_px = 1.0 - yes_ask_price
        cost = (no_px + taker_fee(no_px)) * qty
        shard = self._ensure_shard_balance(ticker, cost)
        cid = f"{BOT_CID_NO}tk-{uuid.uuid4().hex[:10]}"
        r = kpost("/portfolio/events/orders", {
            "ticker": ticker,
            "client_order_id": cid,
            "side": "ask",
            "count": f"{qty:.2f}",
            "price": f"{yes_ask_price:.4f}",
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
        })
        self._shard_balances[shard] = max(0.0, self._shard_balances.get(shard, 0.0) - cost)
        return (r.get("order") or r).get("order_id") or cid
