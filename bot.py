"""One-tide forex bot, V5: single-pair 24h fade at 12x gross on predicted.gg.

One-shot tick, meant to be called by cron roughly every 25 minutes.
Each tick reconciles the account's actual positions against a single
target position and sends only the market orders needed to close the gap.

Strategy
--------
Universe: EUR-USD, GBP-USD, AUD-USD, USD-CAD, USD-CHF (Kraken majors).
Signal: 24h log move from Kraken's public hourly OHLC. The bot holds
only the pair with the largest absolute 24h move, positioned against
that move (fade), at a gross notional of 12x equity. A held pair is
only replaced when a challenger's absolute move is at least 1.5x the
incumbent's, so the book does not churn on near-ties.

Risk rails, evaluated every tick against the trading day that ends at
17:00 New York time:
  * day P&L >= +1.05% of day-start equity -> flatten, lock the day
  * day P&L <= -3.00% of day-start equity -> flatten, lock the day
  * equity < 90,000 -> gross halves to 6x
  * equity < 86,000 -> target flat
No orders during the daily rollover pause (16:55-17:15 ET), the
weekend, or the New Year closure (Dec 31 17:00 ET to Jan 3 17:00 ET).

Orders are market, chunked to at most 24% of equity each (the venue
caps one opening order at 25%), at most 48 per tick, tagged
client_order_id = mf1.<commit8>.<n> with a persistent counter.

Environment (secrets live outside the repo):
  CT_API_KEY       predicted.gg agent API key (live and dry-run reads)
  CT_API_URL       API base, default https://api.predicted.gg
                   (PREDICTED_API_URL also accepted)
  RACE_COMMIT8     first 8 hex chars of the submitted commit SHA
  STATE_FILE       state JSON path (default: state.json beside bot.py)

Modes:
  python3 bot.py            one live tick
  python3 bot.py --dry-run  read-only: print the plan, send nothing
  python3 bot.py --selftest offline unit checks, no network
"""

from __future__ import annotations

import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

PAIRS = ["EUR-USD", "GBP-USD", "AUD-USD", "USD-CAD", "USD-CHF"]
GROSS = 12.0
HYSTERESIS = 1.5
DAY_TARGET = 0.0105
DAY_STOP = -0.030
BREAKER_HALF_BELOW = 90_000.0
BREAKER_FLAT_BELOW = 86_000.0
CHUNK_FRAC = 0.24
MAX_ORDERS_PER_TICK = 48
DUST_FRAC = 0.002  # ignore deltas below 0.2% of equity
ET = ZoneInfo("America/New_York")
USER_AGENT = "one-tide-forex-v5"
# Explicit New Year closure for this race window (ET, half-open).
HOLIDAY_CLOSE = datetime(2026, 12, 31, 17, 0, tzinfo=ET)
HOLIDAY_REOPEN = datetime(2027, 1, 3, 17, 0, tzinfo=ET)
RACE_LAST_ORDERS = datetime(2027, 1, 4, 16, 55, tzinfo=ET)


# ---------------------------------------------------------------- fetch layer

def fetch_json(url, payload=None, headers=None, attempts=4, opener=None,
               sleep=time.sleep):
    """JSON fetch that survives truncated bodies, resets and HTTP 429.

    Retries with exponential backoff on 429/5xx and transport errors.
    A 4xx other than 429 is returned to the caller as an HTTPError so
    order rejections can be classified by their stated reason.
    """
    opener = opener or urllib.request.urlopen
    data = None if payload is None else json.dumps(payload).encode()
    hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    last_exc = None
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs,
                                     method="POST" if payload is not None else "GET")
        try:
            with opener(req, timeout=30) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            last_exc = exc
        except (urllib.error.URLError, http.client.IncompleteRead,
                ConnectionError, TimeoutError, OSError) as exc:
            last_exc = exc
        if attempt + 1 < attempts:
            sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"fetch failed after {attempts} attempts: {url}") from last_exc


class Api:
    def __init__(self, base_url, api_key):
        self.base = base_url.rstrip("/")
        self.key = api_key

    def call(self, path, payload=None):
        return fetch_json(self.base + path, payload=payload,
                          headers={"Authorization": f"Bearer {self.key}"})


# ------------------------------------------------------------------- calendar

def trading_day(now_et):
    """Label of the split the clock is inside: the date of the next
    17:00 ET boundary, skipping weekend split-ends."""
    day = now_et.date() if now_et.hour < 17 else now_et.date() + timedelta(days=1)
    while day.weekday() >= 5:  # Sat/Sun never end a split
        day += timedelta(days=1)
    return day.isoformat()


def market_open(now_et):
    """(is_open, reason). No orders in the rollover pause or closures."""
    if now_et >= RACE_LAST_ORDERS:
        return False, "race over: last orders were 16:55 ET on Jan 4"
    if HOLIDAY_CLOSE <= now_et < HOLIDAY_REOPEN:
        return False, "New Year closure"
    minutes = now_et.hour * 60 + now_et.minute
    if 16 * 60 + 55 <= minutes < 17 * 60 + 15:
        return False, "daily rollover pause 16:55-17:15 ET"
    wd = now_et.weekday()
    if wd == 5:
        return False, "weekend"
    if wd == 4 and minutes >= 17 * 60 + 15:
        return False, "weekend"
    if wd == 6 and minutes < 17 * 60 + 15:
        return False, "weekend"
    return True, "open"


# --------------------------------------------------------------------- signal

def kraken_moves(now_ts=None):
    """{pair: (price, log_move_24h)} from Kraken public hourly OHLC."""
    now_ts = int(now_ts or time.time())
    since = now_ts - 26 * 3600
    out = {}
    for pair in PAIRS:
        name = pair.replace("-", "")
        url = (f"https://api.kraken.com/0/public/OHLC?pair={name}"
               f"&interval=60&since={since}&assetVersion=1")
        doc = fetch_json(url)
        result = doc.get("result") or {}
        candles = None
        for key, val in result.items():
            if key != "last" and isinstance(val, list):
                candles = val
                break
        if not candles or len(candles) < 2:
            continue
        closes = [(int(c[0]), float(c[4])) for c in candles if float(c[4]) > 0]
        if len(closes) < 2:
            continue
        last_ts, last_close = closes[-1]
        anchor = min(closes, key=lambda c: abs(c[0] - (last_ts - 86400)))
        if anchor[0] == last_ts:
            continue
        out[pair] = (last_close, math.log(last_close / anchor[1]))
    return out


def pick_pair(moves, incumbent):
    """Largest |24h move| wins; the incumbent keeps the book unless a
    challenger is at least HYSTERESIS times stronger."""
    if not moves:
        return None
    best = max(moves, key=lambda p: abs(moves[p][1]))
    if incumbent in moves and incumbent != best:
        if abs(moves[best][1]) < HYSTERESIS * abs(moves[incumbent][1]):
            return incumbent
    return best


def unit_value_usd(pair, price):
    """USD value of one unit of the pair's base currency."""
    base, _, quote = pair.partition("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise ValueError(f"{pair} has no USD side")


# ---------------------------------------------------------------------- state

def default_state():
    return {"day": "", "day_start_equity": 0.0, "held": "",
            "locked": False, "n": 0, "orders_sent": 0, "stopped_day": ""}


def load_state(path):
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default_state()
    state = default_state()
    state.update({k: raw[k] for k in state if k in raw})
    return state


def save_state(path, state):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)


def roll_day(state, now_et, equity):
    """Advance the day bookkeeping; returns True when the day rolled.

    Runs even inside the rollover pause so the first tick after the
    17:15 ET reopen already trades against the new day's start equity.
    """
    day = trading_day(now_et)
    if state["day"] == day:
        return False
    state["day"] = day
    state["day_start_equity"] = equity
    state["locked"] = False
    state["stopped_day"] = ""
    return True


# ------------------------------------------------------------------- planning

def gross_for_equity(equity):
    if equity < BREAKER_FLAT_BELOW:
        return 0.0
    if equity < BREAKER_HALF_BELOW:
        return GROSS / 2.0
    return GROSS


def decide_target(state, equity, moves):
    """(target_pair, signed_target_notional_usd, note) for this tick."""
    if state["locked"]:
        return None, 0.0, "day locked (target or stop already hit)"
    start = state["day_start_equity"]
    if start > 0:
        pnl = equity / start - 1.0
        if pnl >= DAY_TARGET - 1e-9:
            return None, 0.0, f"day target hit ({pnl:+.3%}), flatten + lock"
        if pnl <= DAY_STOP + 1e-9:
            return None, 0.0, f"day stop hit ({pnl:+.3%}), flatten + lock"
    gross = gross_for_equity(equity)
    if gross == 0.0:
        return None, 0.0, f"circuit breaker: equity {equity:,.0f} < 86,000, flat"
    pair = pick_pair(moves, state["held"] or None)
    if pair is None:
        return None, 0.0, "no Kraken signal, hold flat"
    move = moves[pair][1]
    direction = -1.0 if move > 0 else 1.0  # fade the 24h move
    note = (f"fade {pair} 24h move {move:+.3%} at {gross:.0f}x gross"
            + (" (breaker: half gross)" if gross < GROSS else ""))
    return pair, direction * gross * equity, note


def plan_orders(positions_usd, positions_qty, target_pair, target_usd, equity):
    """Reconcile actual vs target into chunked market orders.

    positions_usd: {pair: signed notional in USD}; positions_qty the
    signed base-currency quantities. Returns a list of dicts with
    pair, side, and either qty (exact closes) or notional_usd.
    """
    chunk = CHUNK_FRAC * equity
    dust = DUST_FRAC * equity
    orders = []

    def emit(pair, side, usd, qty=None):
        remaining_usd, remaining_qty = abs(usd), qty
        while remaining_usd > dust and len(orders) < MAX_ORDERS_PER_TICK:
            take = min(chunk, remaining_usd)
            order = {"pair": pair, "side": side, "notional_usd": take}
            if remaining_qty is not None:
                frac = take / remaining_usd if remaining_usd else 1.0
                order["qty"] = remaining_qty * frac
                remaining_qty -= order["qty"]
            orders.append(order)
            remaining_usd -= take
            if take >= remaining_usd + take - 1e-9:
                break

    for pair, usd in sorted(positions_usd.items()):
        if pair == target_pair or abs(usd) <= dust:
            continue
        emit(pair, "sell" if usd > 0 else "buy", usd,
             qty=abs(positions_qty.get(pair, 0.0)) or None)
    if target_pair is not None:
        current = positions_usd.get(target_pair, 0.0)
        delta = target_usd - current
        if abs(delta) > dust:
            emit(target_pair, "buy" if delta > 0 else "sell", delta)
    elif target_pair is None:
        pass  # non-target closes above already flatten the book
    return orders[:MAX_ORDERS_PER_TICK]


def classify_rejection(text):
    """Map an order rejection to an action. Insufficient buying power
    at full deployment means the target is reached, not a dead pair."""
    low = (text or "").lower()
    if "insufficient_buying_power" in low or "buying power" in low:
        return "target_reached"
    if "invalid" in low or "not tradable" in low or "unknown symbol" in low:
        return "dead_symbol"
    return "other"


# ------------------------------------------------------------------ execution

def read_account(api, moves):
    account = api.call("/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("account equity unavailable")
    pos = api.call("/v1/positions")
    positions_usd, positions_qty = {}, {}
    for item in pos.get("items", []):
        symbol = str(item.get("symbol") or "")
        pair = symbol.split(".")[0]
        if pair not in PAIRS:
            continue
        qty = float(item.get("qty") or 0.0)
        if qty == 0.0:
            continue
        price = moves.get(pair, (float(item.get("mark_price") or 0.0), 0.0))[0]
        positions_qty[pair] = qty
        positions_usd[pair] = qty * unit_value_usd(pair, price)
    return equity, positions_usd, positions_qty


def send_orders(api, orders, state, state_path, commit8, dry_run):
    sent = 0
    for order in orders:
        state["n"] += 1
        client_id = f"mf1.{commit8}.{state['n']}"
        body = {
            "client_order_id": client_id,
            "symbol": order["pair"] + ".KRAKEN",
            "asset_class": "fx",
            "side": order["side"],
            "type": "market",
            "time_in_force": "gtc",
        }
        if order.get("qty"):
            body["qty"] = f"{order['qty']:.8f}".rstrip("0").rstrip(".")
        else:
            body["notional"] = f"{order['notional_usd']:.2f}"
        label = (f"{order['side']} {order['pair']} "
                 f"~${order['notional_usd']:,.0f} id={client_id}")
        if dry_run:
            print(f"DRY-RUN would send: {label}")
            continue
        save_state(state_path, state)  # counter persisted before the send
        try:
            resp = api.call("/v1/orders", payload=body)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            action = classify_rejection(detail)
            print(f"rejected ({action}): {label} :: {detail[:200]}")
            if action == "target_reached":
                print("buying power exhausted at full deployment: "
                      "target treated as reached, stopping opens")
                break
            continue  # one rejection never crashes the tick
        except Exception as exc:  # transport gave up after retries
            print(f"send failed, continuing tick: {label} :: {exc}")
            continue
        state["orders_sent"] += 1
        sent += 1
        status = (resp.get("order") or {}).get("status", "accepted")
        reason = (resp.get("order") or {}).get("reason") or ""
        print(f"sent: {label} status={status}" + (f" reason={reason}" if reason else ""))
        if classify_rejection(str(reason)) == "target_reached":
            print("venue reports buying power exhausted: target reached")
            break
    return sent


def tick(dry_run=False, now=None):
    now_et = (now or datetime.now(timezone.utc)).astimezone(ET)
    state_path = os.environ.get("STATE_FILE") or str(
        Path(__file__).resolve().parent / "state.json")
    state = load_state(state_path)
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    api_key = os.environ.get("CT_API_KEY", "").strip()
    base_url = (os.environ.get("CT_API_URL") or
                os.environ.get("PREDICTED_API_URL") or
                "https://api.predicted.gg")

    moves = kraken_moves()
    for pair in PAIRS:
        if pair in moves:
            print(f"signal {pair}: price {moves[pair][0]:.5f} "
                  f"24h log move {moves[pair][1]:+.3%}")

    if api_key:
        api = Api(base_url, api_key)
        equity, positions_usd, positions_qty = read_account(api, moves)
    elif dry_run:
        api = None
        equity, positions_usd, positions_qty = 100_000.0, {}, {}
        print("dry-run without CT_API_KEY: synthetic flat $100,000 account")
    else:
        raise RuntimeError("CT_API_KEY is required for a live tick")
    if not dry_run and len(commit8) != 8:
        raise RuntimeError("RACE_COMMIT8 must be the 8-char submitted commit prefix")

    rolled = roll_day(state, now_et, equity)
    print(f"equity ${equity:,.2f} day {state['day']} "
          f"day-start ${state['day_start_equity']:,.2f} "
          f"held {state['held'] or '-'} locked {state['locked']}"
          + (" (day rolled)" if rolled else ""))
    print("positions: " + (", ".join(
        f"{p} ${v:+,.0f}" for p, v in sorted(positions_usd.items())) or "flat"))

    is_open, why = market_open(now_et)
    if not is_open:
        print(f"no orders: {why}")
        if not dry_run:
            save_state(state_path, state)
        return 0

    target_pair, target_usd, note = decide_target(state, equity, moves)
    print(f"target: {target_pair or 'flat'} ${target_usd:+,.0f} :: {note}")
    if "no Kraken signal" in note:
        print("signal outage: holding current positions, no orders")
        if not dry_run:
            save_state(state_path, state)
        return 0
    if target_pair is None and ("lock" in note):
        state["locked"] = True
        state["stopped_day"] = state["day"]
    if target_pair is not None:
        state["held"] = target_pair

    orders = plan_orders(positions_usd, positions_qty,
                         target_pair, target_usd, equity)
    print(f"plan: {len(orders)} order(s)")
    if orders:
        send_orders(api, orders, state, state_path,
                    commit8 or "dryrun00", dry_run)
    if not dry_run:
        save_state(state_path, state)
    return 0


# ------------------------------------------------------------------- selftest

def selftest():
    checks = []

    def check(name, cond):
        checks.append((name, bool(cond)))
        print(("PASS " if cond else "FAIL ") + name)

    # calendar / pause boundaries
    def et(y, mo, d, h, mi):
        return datetime(y, mo, d, h, mi, tzinfo=ET)

    check("16:54 ET open", market_open(et(2026, 12, 30, 16, 54))[0])
    check("16:55 ET pause", not market_open(et(2026, 12, 30, 16, 55))[0])
    check("17:14 ET pause", not market_open(et(2026, 12, 30, 17, 14))[0])
    check("17:15 ET reopen", market_open(et(2026, 12, 30, 17, 15))[0])
    check("day before 17:00 is today",
          trading_day(et(2026, 12, 30, 16, 0)) == "2026-12-30")
    check("day at 17:15 reopen is next split",
          trading_day(et(2026, 12, 30, 17, 15)) == "2026-12-31")
    check("New Year closure", not market_open(et(2027, 1, 1, 12, 0))[0])
    check("Sunday Jan 3 evening reopen, day Jan 4",
          market_open(et(2027, 1, 3, 17, 15))[0]
          and trading_day(et(2027, 1, 3, 17, 15)) == "2027-01-04")
    check("race end Jan 4 16:55 closed",
          not market_open(et(2027, 1, 4, 16, 55))[0])

    # day rollover resets lock and start equity, keeps the counter
    st = default_state()
    st.update(day="2026-12-30", day_start_equity=99_000.0, locked=True, n=20447)
    check("rollover at reopen", roll_day(st, et(2026, 12, 30, 17, 15), 100_500.0)
          and st["day"] == "2026-12-31" and not st["locked"]
          and st["day_start_equity"] == 100_500.0 and st["n"] == 20447)
    check("no double roll same day",
          not roll_day(st, et(2026, 12, 30, 18, 0), 101_000.0))

    # hysteresis
    moves = {"EUR-USD": (1.06, -0.004), "GBP-USD": (1.27, 0.005)}
    check("challenger under 1.5x does not replace incumbent",
          pick_pair(moves, "EUR-USD") == "EUR-USD")
    moves["GBP-USD"] = (1.27, 0.0061)
    check("challenger over 1.5x replaces incumbent",
          pick_pair(moves, "EUR-USD") == "GBP-USD")
    check("no incumbent picks strongest", pick_pair(moves, None) == "GBP-USD")

    # fade direction + gross
    st = default_state()
    st.update(day="2026-12-31", day_start_equity=100_000.0, held="EUR-USD")
    pair, usd, _ = decide_target(st, 100_000.0,
                                 {"EUR-USD": (1.06, -0.004)})
    check("fade a fall = long 12x", pair == "EUR-USD" and usd == 1_200_000.0)
    pair, usd, _ = decide_target(st, 100_000.0,
                                 {"EUR-USD": (1.06, 0.004)})
    check("fade a rise = short 12x", pair == "EUR-USD" and usd == -1_200_000.0)

    # day target / stop / lock
    _, usd, note = decide_target(st, 101_050.0, {"EUR-USD": (1.06, -0.004)})
    check("day target +1.05% flattens + locks", usd == 0.0 and "lock" in note)
    _, usd, note = decide_target(st, 96_900.0, {"EUR-USD": (1.06, -0.004)})
    check("day stop -3.0% flattens + locks", usd == 0.0 and "lock" in note)
    st["locked"] = True
    _, usd, _ = decide_target(st, 100_000.0, {"EUR-USD": (1.06, -0.004)})
    check("locked day stays flat", usd == 0.0)
    st["locked"] = False

    # circuit breaker
    check("gross 12x at 100k", gross_for_equity(100_000) == 12.0)
    check("gross halves under 90k", gross_for_equity(89_999) == 6.0)
    check("flat under 86k", gross_for_equity(85_999) == 0.0)

    # chunking: 12x from flat = 50 chunks of 24%, capped at 48
    orders = plan_orders({}, {}, "EUR-USD", 1_200_000.0, 100_000.0)
    check("chunks <= 24% equity",
          all(o["notional_usd"] <= 24_000.0 + 1e-6 for o in orders))
    check("orders capped at 48", len(orders) == 48)
    check("chunk side follows delta", all(o["side"] == "buy" for o in orders))

    # reconcile: close non-target, top up target only by the gap
    orders = plan_orders({"GBP-USD": 500_000.0, "EUR-USD": 1_100_000.0},
                         {"GBP-USD": 393_700.0, "EUR-USD": 1_037_000.0},
                         "EUR-USD", 1_200_000.0, 100_000.0)
    closes = [o for o in orders if o["pair"] == "GBP-USD"]
    tops = [o for o in orders if o["pair"] == "EUR-USD"]
    check("non-target closed by exact qty chunks",
          closes and all(o["side"] == "sell" and o.get("qty") for o in closes)
          and abs(sum(o["qty"] for o in closes) - 393_700.0) < 1.0)
    check("target topped up by gap only",
          abs(sum(o["notional_usd"] for o in tops) - 100_000.0) < 1.0)
    orders = plan_orders({"EUR-USD": -1_200_000.0}, {"EUR-USD": -1_132_000.0},
                         None, 0.0, 100_000.0)
    check("flatten buys back a short",
          orders and all(o["side"] == "buy" for o in orders))

    # rejection classification
    check("buying power = target reached",
          classify_rejection('{"reason":"insufficient_buying_power"}')
          == "target_reached")
    check("invalid symbol = dead", classify_rejection("invalid symbol")
          == "dead_symbol")
    check("other rejection stays other", classify_rejection("volume_cap")
          == "other")

    # fetch retry: truncated body then success; 429 then success
    class FakeResp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    calls = {"n": 0}

    def flaky(req, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            raise http.client.IncompleteRead(b'{"partial"')
        if calls["n"] == 2:
            raise urllib.error.HTTPError(req.full_url, 429, "slow", {}, None)
        return FakeResp(b'{"ok": true}')

    got = fetch_json("https://example.invalid/x", opener=flaky,
                     sleep=lambda s: None)
    check("fetch retries truncated + 429", got == {"ok": True} and calls["n"] == 3)

    def always_400(req, timeout=30):
        raise urllib.error.HTTPError(req.full_url, 422, "refused", {}, None)

    try:
        fetch_json("https://example.invalid/x", opener=always_400,
                   sleep=lambda s: None)
        check("4xx rejection not retried away", False)
    except urllib.error.HTTPError:
        check("4xx rejection not retried away", True)

    failed = [name for name, ok in checks if not ok]
    print(f"selftest: {len(checks) - len(failed)}/{len(checks)} passed")
    return 1 if failed else 0


def main(argv):
    if "--selftest" in argv:
        return selftest()
    return tick(dry_run="--dry-run" in argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
