# SportAlpha: single-venue mispricing scanners (Kalshi / Polymarket US)

These are read-only scanners. They look for mispriced sports markets on **Kalshi**
and **Polymarket US** (`api.polymarket.us`, the CFTC-regulated venue), checking
each venue on its own. Nothing here places orders.

> Earlier versions of this repo tried Kalshi ↔ Poly hedge arbitrage. That was
> dropped because the Poly US feed lags and can't be trusted. The hedge code is
> still in git history (`e12ecdf`), and a snapshot of its last uncommitted state
> is in `logs/hedge-code-backup-20261103.tar.gz`.

## Scanners

### 1. Newly opened markets: `scripts/new_markets.py`

This shows what just opened, as **two tables**. Both are grouped by category:
Sports (by sport), Politics/Elections, Entertainment, Crypto, Financials, ...

1. **New events** (`logs/new_events-<time>.csv`): games or events listed for the
   first time. "First time" means the earliest market of the whole event opened
   inside the window. One row per event, with its market types listed.
2. **Added markets** (`logs/added_markets-<time>.csv`): older events that just
   got a new market type, such as BTTS, totals, spreads, in-play lines or
   goalscorers. One row per event × market type, not one row per option. Each
   row also shows when the event was first listed (`game_opened`).

Notes:
- **Timestamps:** Kalshi markets use `open_time`; Poly markets use `createdAt`.
- **When an event was first listed:** Poly uses the event's `createdAt`.
  Kalshi uses the earliest `open_time` across the event's markets and its game's
  main (winner) event.
- **Game start time:** Poly gives the game start. Kalshi's comes from the
  milestones API; when that's missing, the expiration time is shown with a `~`.
- **LIVE** marks games that already started; `--hide-live` drops them.
- **Arb flag:** for mutually exclusive events, Σask < 1 is flagged as a
  model-free arb, before fees.
- **CSV files:** both are always written. The terminal shows counts per
  table, and prints a table's rows when it has at most `--print-max` of them
  (default 40; `0` = never). With `--watch`, new rows are appended to the same
  two files.

```bash
python scripts/new_markets.py                              # everything, last 60 min
python scripts/new_markets.py --since 30 --category soccer --hide-live
python scripts/new_markets.py --category politics elections
python scripts/new_markets.py --watch 60                   # re-poll, append unseen rows
```

### 2. Soccer derivative fair-pricer: `scripts/soccer_fair.py`

For each upcoming game on each venue:

1. Take that venue's own main markets as the truth. These are the 3-way result
   (mid prices with the vig removed) and one full-match total line. The line is
   the most-traded one whose mid is between 30c and 70c.
2. Fit a Dixon-Coles goal model to them. It has three parameters: goal rates
   λ1 and λ2, and ρ, a correction for low scores.
3. Price every derivative market the venue lists from that model, then compare
   with the book.

The derivatives covered are totals, team totals, handicaps, BTTS, correct
score, first to score, and their 1st- and 2nd-half versions.

Edge is the per-contract profit after the taker fee, on the better side:

- Buy YES at the ask: `fair − ask − fee`.
- Buy NO at `1 − bid`: `bid − fair − fee`.

```bash
python scripts/soccer_fair.py                         # both venues, next 48h, summary
python scripts/soccer_fair.py --game arsenal          # full table (fair prob + odds) for matching games
python scripts/soccer_fair.py --all --csv logs/fair.csv
```

The model lives in `src/sportalpha_arb/soccer_model.py`. It is pure Python, so
the scanners don't need numpy or scipy.

Caveats:
- **Half-time markets aren't calibrated yet.** The 1st- and 2nd-half rows
  depend on `--half`, the share of goals scored in the 1st half (default 0.45).
- **The Poly fee formula is assumed.** The code treats it as
  `feeCoefficient × p(1−p)`. The Kalshi fee is `0.07 × fee_multiplier × p(1−p)`,
  which Kalshi rounds up to the cent.

## Layout

```
scripts/
  new_markets.py   # filter 1: just-opened markets
  soccer_fair.py   # filter 2: soccer derivative fair-pricer
src/sportalpha_arb/
  soccer_model.py  # Dixon-Coles fit + derivative pricing
  clients.py       # venue setup + small parsing helpers shared by the scripts
  kalshi_rest.py   # throttled / retrying / signed Kalshi REST GET
  kalshi_auth.py   # Kalshi RSA-PSS request signing
  poly_rest.py     # throttle + 429 retry around Poly SDK calls
  config.py        # venue credentials from .env
```

## Setup

You need **Python 3.10+**. Then run `pip install -r requirements.txt` inside
`venv/`.

Copy `.env.example` to `.env`. **Both venues need a key**, because the Poly US
SDK signs even read-only requests.

- **Kalshi:** an API key ID plus an RSA private key. Use `KALSHI_ENV=prod`,
  because demo odds aren't real-time. Public endpoints work without a key, but
  the rate limit is lower.
- **Polymarket US:** the API key of a KYC'd account (Ed25519). Set
  `POLYMARKET_KEY_ID`, the base64 `POLYMARKET_SECRET_KEY`, and
  `POLYMARKET_ENV=prod`.

`.env` and `secrets/` are gitignored. Never commit keys.
