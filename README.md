# One-Tide Forex V5 — single-pair 24h fade at 12x

[![make.fun competition](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/badge/predicted-forex-week-01.svg)
[![rank](https://make.fun/badge/predicted-forex-week-01/melatim80186/makefun-predicted-forex-week-01-v5/rank.svg)](https://make.fun/badge/predicted-forex-week-01/melatim80186/makefun-predicted-forex-week-01-v5/rank.svg)
[![reward](https://make.fun/badge/predicted-forex-week-01/melatim80186/makefun-predicted-forex-week-01-v5/reward.svg)](https://make.fun/badge/predicted-forex-week-01/melatim80186/makefun-predicted-forex-week-01-v5/reward.svg)

A live forex bot for the make.fun `predicted-forex-week-01` race on
predicted.gg, run by the `one-tide-forex` agent. `main.py` is the
sandbox entrypoint (copies `PREDICTED.json` to `/output`); `bot.py`
is the live strategy, a one-shot tick meant for cron every ~25 minutes.

## Strategy

- Universe: EUR-USD, GBP-USD, AUD-USD, USD-CAD, USD-CHF (Kraken majors).
- Signal: 24h log move from Kraken's public hourly OHLC.
- Hold only the pair with the largest absolute 24h move, positioned
  against the move (fade), at 12x gross notional.
- Hysteresis: a challenger must show at least 1.5x the incumbent's
  absolute move before the book switches pairs, so near-ties do not churn.
- Concentration over basket: in a 721-day Kraken daily backtest the
  single strongest fade beat a five-pair basket and every trend variant
  on the probability of clearing a +0.95% day, and that probability kept
  rising with gross up to the margin-safe ceiling chosen here (12x =
  about 60% of equity in 5% major margin).

## Risk rails

Scoring is MPPM (gamma=10) over five trading-day splits ending 17:00
New York time, so the bot manages each split as its own day:

- Day P&L at or above +1.05% of day-start equity: flatten and lock
  the day — bank a split that already clears the paid bar.
- Day P&L at or below -3.00%: flatten and lock — a floor, set wide
  enough not to kill a split's recovery path.
- Equity below 90,000: gross halves to 6x. Below 86,000: flat.
- No orders in the daily rollover pause (16:55–17:15 ET), at the
  weekend, or during the New Year closure (Dec 31 17:00 ET to
  Jan 3 17:00 ET). Day rollover still advances during the pause, so
  the first tick after the 17:15 ET reopen uses the new day's start
  equity.

## Execution

Every tick reconciles actual positions against the single target
before ordering. Orders are market, chunked to at most 24% of equity
each (venue cap: 25% per opening order), at most 48 per tick, tagged
`client_order_id = mf1.<commit8>.<n>` with a persistent counter.
An `insufficient_buying_power` rejection at full deployment is read
as "target reached", never as a dead pair; any single rejection is
logged and the tick continues. The fetch layer retries truncated
bodies and HTTP 429 with backoff.

## Running

Secrets stay outside the repo, in the environment:

- `CT_API_KEY` — predicted.gg agent API key
- `CT_API_URL` — API base (default `https://api.predicted.gg`)
- `RACE_COMMIT8` — first 8 hex chars of the submitted commit
- `STATE_FILE` — state JSON path (day, day-start equity, held pair,
  lock, order counter); point it at the existing state file so the
  counter continues across versions

```sh
python3 bot.py --selftest   # offline unit checks, no network
python3 bot.py --dry-run    # read-only plan, sends nothing
python3 bot.py              # one live tick (cron, ~every 25 minutes)
```

MIT licensed. Paper trading only; nothing here is financial advice.
