# SportAlpha: wide bid/ask spread scanner (Kalshi / Polymarket US)

`scripts/wide_spread.py` is a read-only scanner for **Kalshi** and **Polymarket
US** (`api.polymarket.us`). Nothing here places orders.

Finds **upcoming game markets in the chosen leagues whose book is wide or empty**:
the idea is to rest a low bid before liquidity arrives and sell once it does.

1. **Book:** `ask − bid ≥ 15c` (`--min-spread`), ignoring fractional dust levels
   smaller than `--min-level-size` (default `1.0`). A missing bid counts as 1c
   and a missing ask as 99c, so a market with only a 5c ask doesn't qualify.
2. **Time to the event:** between `--min-hours` (default 24) and `--max-hours`
   (default 720 = 30 days; `0` = no cap).
   - Kalshi uses `occurrence_datetime` (≈ the event's expected end). `close_time`
     is often days after the event, so it isn't used.
   - Poly uses `gameStartTime`, or `endDate` for futures and markets without one.
3. **Traded & non-lopsided pricing:**
   - Traded at least once (optional `--min-volume` floor, default `0`) and has a
     last trade price (Kalshi reads `volume_fp` + `last_price_dollars` from the
     market list; Poly reads live book + stats over parallel websockets).
   - Last trade price within `[--min-price, --max-price]` (default `0.10..0.90`),
     `bid ≤ max_price − 0.05`, `ask ≥ min_price + 0.10`.
   - Drops dead underdogs (`bid ≤ 0.05` with `ask ≤ 0.35`) and stale/dumped
     books where `ask` is ≥ `--max-last-drop` (default `0.15`) below `last`.

**Sports:** soccer, basketball, football and motorsport by default (`--sports`,
exact name, case-insensitive; the flag alone = every sport). Kalshi uses the
series tag, Poly the `eventSubcategory`. Only the sports category is scanned.

**Leagues** (soccer, basketball and football; motorsport is not filtered): the
`LEAGUES` whitelist in the script, matched on Kalshi's event
`product_metadata.competition` and on the Poly slug's league code (`epl` in
`asc-epl-...`). Women's editions count too. US college sports keep Division I
only (FBS/FCS for football, D1 men's/women's for basketball and soccer) and drop
D2/D3. `--all-leagues` turns it off.

- Soccer: top five leagues; Champions / Europa / Conference League; the top-five
  countries' domestic cups; national-team competitions; MLS, Brasileirao, Liga MX
  and Argentina's Primera; matching women's leagues (WSL, Liga F,
  Frauen-Bundesliga, Premiere Ligue, NWSL, ...); NCAA Division I men's/women's
  soccer.
- Basketball: NBA, WNBA, and NCAA Division I men's/women's basketball.
- Football: NFL and NCAA Division I football (FBS + FCS).

**Result markets only.** Soccer, basketball and football keep just the full-game
win/draw/loss (1X2 / moneyline) markets. All to-advance / advance-related
markets (across every sport), spreads, totals, halves and props are dropped.

- Kalshi: `competition_scope` is `Game` (winner series only; `*ADVANCE` and any
  advance-related series/markets are excluded) or `Regulation Time Moneyline`
  (the cups' 90-minute 1X2).
- Poly: `sportsMarketType` is `soccer_team_full_time_winner`,
  `basketball_team_full_game_winner`, or `football_team_full_game_winner`
  (`soccer_game_to_advance` and any advance-related markets are excluded).

Motorsport keeps race markets and drops season-long ones. Poly types every F1
race market as a future, so a race date in the slug decides there.
`--include-futures` turns all of this off.

The terminal shows progress, then only the counts. The qualifying markets are
grouped by game and written to `logs/wide_spread-<time>.csv`, one row per game,
per venue and largest total volume first: league, game, event time and hours to it, how many
markets qualify, their total volume, the game key, and in the last column
(`market_list`) every qualifying market's key (Kalshi ticker / Poly slug), one
per line, largest volume first.

- Kalshi: a game's markets can sit in several series (winner, advance, ...)
  whose event tickers share a suffix (`KXFACUPGAME-26DEC05MUNCOV`,
  `KXFACUPADVANCE-26DEC05MUNCOV`); that suffix is the game.
- Poly: gives each spread / total its own event, so the game comes from the
  market slug (league code + team codes + date: `asc-lg1-tou-psg-2026-12-04-...`
  → `lg1-tou-psg-2026-12-04`), which is also the slug of the game's main event
  and gives its title.

**Dedup:** a market whose key already appears in any earlier
`logs/wide_spread-*.csv` is dropped. A game is written only if it has at least
one new qualifying market, and its row lists only the new ones. If nothing is
new, no CSV is written. `--no-dedup` turns it off. Deleting old CSVs from `logs/`
lets their markets show up again.

```bash
python scripts/wide_spread.py                          # soccer/basketball/motorsport
python scripts/wide_spread.py --sports Soccer Football  # football = American
python scripts/wide_spread.py --min-spread 0.20        # stricter spread floor
python scripts/wide_spread.py --min-hours 72 --max-hours 0
```

## Layout

```
scripts/
  wide_spread.py   # read-only scanner
  run_bot.py       # 24/7 stateless auto-trading daemon (--dry-run supported)
deploy/
  sportalpha.service  # AWS EC2 systemd unit
src/sportalpha_arb/
  clients.py       # venue setup + small parsing helpers
  kalshi_rest.py   # throttled / retrying / signed Kalshi REST (GET/POST/DELETE)
  kalshi_auth.py   # Kalshi request signing (Ed25519 or RSA-PSS)
  poly_rest.py     # throttle + 429 retry around Poly SDK calls
  exec_types.py    # shared Book / OpenOrder / Position dataclasses
  kalshi_exec.py   # Kalshi V2 order & portfolio adapter
  poly_exec.py     # Polymarket US order & portfolio adapter
  strategy.py      # stateless V1 decision logic
  config.py        # venue credentials from .env
```

## 24/7 Bot & AWS Deployment

`scripts/run_bot.py` is completely stateless (no SQLite, no log files). Every
cycle it pulls live balances, open orders, positions and order books directly
from Kalshi and Polymarket US:

- **Fast loop** (`--interval 300`, 5m): two-sided YES + NO Post-Only quoting
  when flat (requiring at least `6c` discount below `last` via
  `--min-last-discount 0.06` and canceling the opposite side once one side
  fills), chasing only when competing bids ahead total ≥ `$10`
  (`--min-outbid-notional 10`), and closing positions when tight or approaching
  kickoff.
- **Slow loop** (`--scan-interval 1800`, 30m): refresh candidate watchlist.
- **Exits**: IOC close (YES at `bid`, NO at `ask`) when `ask - bid <= 0.05`
  (`--close-spread`) or during the pre-kickoff window `(0.5h .. 1.5h]`
  (`--manual-window-hours 0.5`, `--force-exit-hours 1.5`). Positions within
  `<= 0.5h` of kickoff (or live) are assumed manual and left untouched.

```bash
# 1. Safe single-cycle dry-run locally
./venv/bin/python scripts/run_bot.py --dry-run --once

# 2. Deploy on AWS EC2 (recommended: t4g.small in us-east-1, Ubuntu 24.04)
sudo cp deploy/sportalpha.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sportalpha
sudo journalctl -u sportalpha -f
```

Remove `--dry-run` in `deploy/sportalpha.service` (then `daemon-reload` +
`restart`) once dry-run output looks right.

## Setup

You need **Python 3.10+**. Then run `pip install -r requirements.txt` inside
`venv/`.

Copy `.env.example` to `.env`. **Both venues need a key**, because the Poly US
SDK signs even read-only requests.

- **Kalshi:** an API key ID plus its private key (Ed25519, the default, or RSA). In `.env` wrap the multi-line PEM in double quotes. Use `KALSHI_ENV=prod`,
  because demo odds aren't real-time. Public endpoints work without a key, but
  the rate limit is lower.
- **Polymarket US:** the API key of a KYC'd account (Ed25519). Set
  `POLYMARKET_KEY_ID`, the base64 `POLYMARKET_SECRET_KEY`, and
  `POLYMARKET_ENV=prod`.

`.env` and `secrets/` are gitignored. Never commit keys.
