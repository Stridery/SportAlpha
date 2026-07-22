#!/usr/bin/env python3
"""Print every Polymarket US market slug for an event.

Usage:
  python scripts/find_poly_slug.py <event_id_or_slug>
    e.g.  54102
    e.g.  wnba-wsh-gsv-2026-07-20

Accepts a Polymarket US event id (int) OR event slug (string). Must be from the
US platform, not international. Output lists each market (moneyline first) with a
paste-ready `poly_market_slug` line and which outcome its price represents.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from sportalpha_arb.config import load_poly_creds  # noqa: E402

# moneyline first (easiest to pair across venues), then spreads, totals, rest
_TYPE_ORDER = {"moneyline": 0, "spreads": 1, "spread": 1, "totals": 2, "total": 2, "futures": 3}


def _outcomes(m: dict) -> list[str]:
    outs = m.get("outcomes")
    if isinstance(outs, str):
        try:
            outs = json.loads(outs)
        except Exception:
            outs = [outs]
    return [str(x) for x in outs] if isinstance(outs, list) else []


def _mtype(m: dict) -> str:
    t = str(m.get("marketType") or m.get("sportsMarketTypeV2") or "").lower()
    return t.replace("sports_market_type_", "")


def _print_event(ev: dict):
    print("=" * 74)
    print(f"EVENT  {ev.get('slug')}   |   {ev.get('title')}   |   start={ev.get('startTime')}")
    mkts = sorted(ev.get("markets") or [], key=lambda m: _TYPE_ORDER.get(_mtype(m), 9))
    for m in mkts:
        outs = _outcomes(m)
        if len(outs) >= 2:
            side = f"price = P({outs[0]})   (other side {outs[1]} = 1 - price)"
        elif outs:
            side = f"price = P({outs[0]})"
        else:
            side = ""
        print(f"\n  [{_mtype(m) or '?'}]  {str(m.get('question') or '')[:66]}")
        print(f"    poly_market_slug: \"{m.get('slug')}\"")
        if side:
            print(f"    # {side}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("event", help="Polymarket US event id (int) OR event slug (string)")
    args = ap.parse_args()

    pc = load_poly_creds()
    if not pc.enabled:
        print("no Polymarket US creds in .env (POLYMARKET_KEY_ID / _SECRET_KEY)", file=sys.stderr)
        sys.exit(1)

    from polymarket_us import PolymarketUS
    cli = PolymarketUS(key_id=pc.key_id, secret_key=pc.secret_key, api_base_url=pc.api_base_url)

    # int -> by id, otherwise treat as an event slug
    try:
        resp = cli.events.retrieve(int(args.event))
    except ValueError:
        try:
            resp = cli.events.retrieve_by_slug(args.event)
        except Exception as e:  # noqa: BLE001
            code = getattr(getattr(e, "response", None), "status_code", "?")
            print(f"event slug {args.event!r} not found (HTTP {code}). "
                  f"Is it a Polymarket US event slug (not international)?", file=sys.stderr)
            sys.exit(1)
    except Exception as e:  # noqa: BLE001
        code = getattr(getattr(e, "response", None), "status_code", "?")
        print(f"event id {args.event} not found (HTTP {code}). "
              f"Is it a Polymarket US id (not international)?", file=sys.stderr)
        sys.exit(1)

    _print_event(resp.get("event", resp) if isinstance(resp, dict) else resp)


if __name__ == "__main__":
    main()
