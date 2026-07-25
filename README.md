# SportAlpha — latency-arb test harness (Kalshi ↔ Polymarket US)

Read-only harness to check whether **Kalshi** and **Polymarket US** show price
inconsistencies on the same sports outcome — the precondition for any
cross-venue latency arbitrage. It does **not** place orders. Execution and
latency measurement come later, only if a real window shows up.

> Both venues are the **US** ones (Kalshi, and `api.polymarket.us` — the
> CFTC-regulated Polymarket, NOT international). Data must match where you'd
> actually trade.

## What it does now

- Connects to both venues' **market-data WebSockets** for ONE hand-picked pair.
- Stamps every event with **one shared clock** (single process) so Kalshi vs
  Poly timing is directly comparable for lead-lag.
- Normalizes both sides to an implied probability in `[0,1]`.
- Runs a pluggable **strategy** (first one: `divergence`) that flags a
  *crossable* inconsistency (buy cheap venue's ask, sell rich venue's bid).
- Logs everything to JSONL for offline analysis.

## Layout

```
config/markets.example.yaml     # copy to markets.yaml, hand-fill ONE pair
src/sportalpha_arb/
  clock.py        # single unified timestamp source
  events.py       # BookTop / PairState / Signal
  sinks.py        # async JSONL writer
  config.py       # load YAML config + venue creds from .env
  kalshi_auth.py  # Kalshi RSA-PSS WS signing
  kalshi_ws.py    # Kalshi market-data client (orderbook -> BookTop)
  poly_us_ws.py   # Polymarket US client (wraps official SDK -> BookTop)
  strategy/
    base.py       # Strategy ABC (on_update -> Signals); read-only
    divergence.py # first strategy: crossable price inconsistency
  runner.py       # wires clients -> state -> strategy -> sinks
scripts/collect.py  # entrypoint
```

Add a strategy by subclassing `Strategy`, registering it in
`strategy/__init__.py::STRATEGIES`, then set `strategy.name` in the config.

## Requirements

- **Python 3.10+** (the `polymarket-us` SDK requires it).
- `pip install -r requirements.txt`

## Credentials (BOTH venues need one)

Unlike international Polymarket, the US SDK signs even the read-only market feed,
so **both** venues require a key. Copy `.env.example` -> `.env`:

- **Kalshi**: create an API key (RSA keypair) in your account; save the private
  key to `secrets/kalshi_private_key.pem`, put the key id in `.env`. Use
  `KALSHI_ENV=demo` while testing.
- **Polymarket US**: needs a **KYC'd** Polymarket US account; create an API key
  (Ed25519). Put `POLYMARKET_KEY_ID` and the base64 `POLYMARKET_SECRET_KEY` in
  `.env`.

`.env` and `secrets/` are gitignored — never commit keys.

## Pick a game & fill the config

1. **Kalshi**: find the game's markets, e.g.
   `GET /events?series_ticker=KXEPLGAME&status=open&with_nested_markets=true`
   → copy the `market_ticker` for the outcome you want (e.g. home win).
2. **Polymarket US**: list markets via the SDK / `api.polymarket.us` (grouped by
   `eventSlug`) → take the `slug` of the market whose `outcome` is the SAME thing.
3. Put both in `config/markets.yaml` as one pair. **Verify they mean the same
   outcome** (Kalshi soccer is 3-way; match the exact outcome).

## Run

```bash
python scripts/collect.py --config config/markets.yaml --minutes 180
# single-leg debugging:
python scripts/collect.py --config config/markets.yaml --kalshi-only --minutes 5
python scripts/collect.py --config config/markets.yaml --poly-only  --minutes 5
```

Output lands in `data/runs/<timestamp>/`.

## FIRST-RUN CHECK (important)

Venue wire formats/units drift. On the first live run, eyeball `raw_kalshi.jsonl`
and `raw_poly.jsonl` and confirm the assumptions (flagged `WIRE-FORMAT NOTE` /
comments in the clients):
- Kalshi orderbook prices in **cents** (`_to_prob` also tolerates dollars).
- Polymarket US `bestBid`/`bestAsk` come as `{"value","currency"}`; we treat the
  value as USD == probability in `[0,1]`.
If a field differs, fix the one client and rerun — raw logs mean no data is lost.

## Reading the output

- `ticks.jsonl` — normalized top-of-book per update (both venues, shared clock).
  Line up the two series on `recv_ts` for lead-lag.
- `signals.jsonl` — moments a crossable gap (`best_edge >= edge_threshold`)
  appeared, with direction and both books. `mid_gap` (kalshi−poly) is included.




aec-	moneyline(胜负)	aec-wnba-lv-tor-2026-07-20(outcomes: Aces/Toronto)
asc-	让分 spread	asc-wnba-lv-tor-2026-07-20-neg-11pt5(-11.5)
tsc-	大小分 total	tsc-wnba-lv-tor-2026-07-20-184pt5(o/u 184.5)
tec-

source venv/bin/activate
python scripts/find_poly_slug.py 
python scripts/collect.py --config config/markets.yaml --quiet --minutes 120