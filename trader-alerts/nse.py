#!/usr/bin/env python3
"""The Indian market (NSE) for every skill. Standard library only.

Loaded only when the market is IN ("market": "IN" in trader/config.json, or
--market IN). The US code does not use it. The other skills import it from
this folder, so keep the trader-* folders side by side.

It holds the clock (Asia/Kolkata is a fixed UTC+05:30: India has no daylight
saving, so no time zone files are needed), the holiday calendar
(nse-calendar.json), NSE symbols, the tick-size ladder, the intraday cost
constants and the IN defaults for trader/config.json.

The cost rates and tick ladder change from time to time. Check them against
your broker and NSE, and override them in trader/config.json ("costs",
"tick_sizes").
"""

import datetime
import json
import os
import re
import urllib.parse
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

HERE = os.path.dirname(os.path.abspath(__file__))
CALENDAR_FILE = os.path.join(HERE, "nse-calendar.json")
OVERRIDE_FILE = os.path.join("trader", "nse-calendar.json")
SUFFIX = ".NS"
SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,14}\.NS$")
IST = datetime.timedelta(hours=5, minutes=30)
EPOCH = datetime.datetime(1970, 1, 1)
ZONE = "IST"
EXCHANGE = "NSE"

# Defaults when "market" is IN. Money keys end in _inr; the US _usd keys are ignored.
DEFAULTS = {
    "budget": None,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_inr": 80000,
    "min_order_inr": 500,
    "max_loss_per_trade_inr": 500,
    "max_daily_loss_inr": 1500,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "no_entries_before": "09:30",
    "no_entries_after": "14:45",
    "flat_by": "15:10",
    "fractional": False,
    "broker": "kite",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "pdt_guard": False,
    "min_price_inr": 50,
    "min_traded_value_inr": 100000000,   # 10 crore rupees in the last session
}
MONEY_KEYS = ("max_order", "min_order", "max_loss_per_trade", "max_daily_loss")

# Intraday equity charges, Zerodha's page https://zerodha.com/charges read 2026-12-01.
COSTS = {
    "brokerage_pct": 0.03,        # per executed order, the lower of this and the cap
    "brokerage_max": 20.0,
    "stt_sell_pct": 0.025,
    "exchange_txn_pct": 0.00307,  # NSE, both sides
    "sebi_pct": 0.0001,           # Rs 10 a crore, both sides
    "stamp_buy_pct": 0.003,
    "gst_pct": 18.0,              # on brokerage + exchange + SEBI charges
}

# NSE cash-market tick ladder (circular NSE/CMTR/67133, from 2025-04-15): (price up to, tick).
# NSE picks the band from last month's closing price; this uses the price in hand.
# If a stock sits near a band edge, set its tick in config "tick_sizes".
TICK_LADDER = (("250", "0.01"), ("1000", "0.05"), ("5000", "0.10"), ("10000", "0.50"),
               ("20000", "1.00"), (None, "5.00"))


class NseError(Exception):
    pass


# ---------------------------------------------------------------- clock

def to_local(utc):
    """Aware or naive UTC -> naive Asia/Kolkata wall-clock time."""
    if utc.tzinfo is not None:
        utc = utc.astimezone(datetime.timezone.utc)
    return utc.replace(tzinfo=None) + IST


def to_utc(local):
    return local - IST


def offset_hours(utc):
    return 5.5


def ts_to_local(ts):
    """Unix seconds -> naive IST. Never uses the machine's time zone."""
    return EPOCH + datetime.timedelta(seconds=int(ts)) + IST


def _time(text, what):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(text))
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise NseError("%s in the NSE calendar wants HH:MM, got %r" % (what, text))
    return datetime.time(int(m.group(1)), int(m.group(2)))


# ---------------------------------------------------------------- calendar

def load_calendar(path=None):
    """The editable calendar: `path`, else trader/nse-calendar.json, else the shipped file."""
    if not path:
        path = OVERRIDE_FILE if os.path.exists(OVERRIDE_FILE) else CALENDAR_FILE
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        holidays = {}
        for day, name in doc["holidays"].items():
            datetime.date.fromisoformat(day)
            holidays[day] = str(name)
        return {
            "holidays": holidays,
            "confirmed_years": tuple(sorted(int(y) for y in doc["confirmed_years"])),
            "pre_open": _time(doc["pre_open"], "pre_open"),
            "open": _time(doc["open"], "open"),
            "close": _time(doc["close"], "close"),
            "daily_bar_final": _time(doc["daily_bar_final"], "daily_bar_final"),
            "path": path,
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise NseError("could not read the NSE calendar %s: %s" % (path, e))


def trading_day(d, cal):
    """(is_trading_day, reason)."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = cal["holidays"].get(d.isoformat())
    if name:
        return False, "NSE holiday: " + name
    return True, ""


def session(d, cal):
    """(open_time, close_time) in IST, or None if closed all day."""
    if not trading_day(d, cal)[0]:
        return None
    return cal["open"], cal["close"]


def year_confirmed(year, cal):
    return year in cal["confirmed_years"]


# ---------------------------------------------------------------- symbols

def normalize(sym):
    """'reliance', 'NSE:RELIANCE', 'M&M.NS' -> 'RELIANCE.NS', 'M&M.NS'."""
    s = str(sym or "").strip().upper()
    if s.startswith("NSE:"):
        s = s[4:]
    if s and not s.endswith(SUFFIX):
        s += SUFFIX
    return s


def valid(sym):
    return bool(SYMBOL.match(str(sym or "")))


def base(sym):
    """RELIANCE.NS -> RELIANCE, the exchange's own trading symbol."""
    s = normalize(sym)
    return s[:-len(SUFFIX)]


def yahoo(sym):
    """The symbol as it goes into a Yahoo URL: M&M.NS -> M%26M.NS."""
    return urllib.parse.quote(normalize(sym), safe=".-")


# ---------------------------------------------------------------- ticks

def _d(x):
    return x if isinstance(x, Decimal) else Decimal(repr(x) if isinstance(x, float) else str(x).strip())


def tick_size(price, symbol=None, overrides=None):
    """The tick for a price: config "tick_sizes" {SYM: tick} first, else the ladder."""
    if symbol and overrides:
        want = normalize(symbol)
        for k, v in overrides.items():
            if normalize(k) == want:
                t = _d(v)
                if t <= 0:
                    raise NseError("tick_sizes %s must be above 0" % k)
                return t
    p = _d(price)
    first = True
    for top, tick in TICK_LADDER:
        # below 250 is 0.01; each higher band includes its own top (1000 is still 0.05)
        if top is None or (p < _d(top) if first else p <= _d(top)):
            return Decimal(tick)
        first = False
    return Decimal(TICK_LADDER[-1][1])


def _round(price, tick, how):
    return (((_d(price) / tick).to_integral_value(rounding=how)) * tick).quantize(Decimal("0.01"))


def floor_tick(price, tick):
    return _round(price, tick, ROUND_FLOOR)


def ceil_tick(price, tick):
    return _round(price, tick, ROUND_CEILING)


def round_tick(price, tick):
    return _round(price, tick, ROUND_HALF_UP)


def on_tick(price, tick):
    return _d(price) % tick == 0


# ---------------------------------------------------------------- costs

def cost_rates(cfg=None):
    rates = dict(COSTS)
    extra = (cfg or {}).get("costs") or {}
    unknown = sorted(set(extra) - set(rates))
    if unknown:
        raise NseError("unknown cost keys in the config: %s (known: %s)" % (", ".join(unknown),
                                                                          ", ".join(sorted(rates))))
    for k, v in extra.items():
        try:
            rates[k] = float(v)
        except (TypeError, ValueError):
            raise NseError("config costs.%s is not a number: %r" % (k, v))
        if rates[k] < 0:
            raise NseError("config costs.%s cannot be negative" % k)
    return rates


def _paise(x):
    return round(x + 1e-9, 2)


def costs(buy_price, sell_price, qty, rates=None):
    """Charges for one intraday round trip (one buy order, one sell order)."""
    r = rates or COSTS
    buy, sell = float(buy_price) * qty, float(sell_price) * qty
    turnover = buy + sell
    brokerage = sum(min(v * r["brokerage_pct"] / 100.0, r["brokerage_max"]) for v in (buy, sell))
    stt = sell * r["stt_sell_pct"] / 100.0
    exchange = turnover * r["exchange_txn_pct"] / 100.0
    sebi = turnover * r["sebi_pct"] / 100.0
    stamp = buy * r["stamp_buy_pct"] / 100.0
    gst = (brokerage + exchange + sebi) * r["gst_pct"] / 100.0
    out = {"brokerage": _paise(brokerage), "stt": _paise(stt), "exchange": _paise(exchange),
           "sebi": _paise(sebi), "stamp": _paise(stamp), "gst": _paise(gst)}
    out["total"] = _paise(sum(out.values()))
    return out


def loss_at_stop(entry, stop, qty, rates=None):
    """Price loss plus round-trip charges if the stop fills at the stop."""
    if qty <= 0:
        return 0.0
    return _paise(qty * (float(entry) - float(stop)) + costs(entry, stop, qty, rates)["total"])


def gain_at_target(entry, target, qty, rates=None):
    """Price gain minus round-trip charges if the target fills at the target."""
    if qty <= 0:
        return 0.0
    return _paise(qty * (float(target) - float(entry)) - costs(entry, target, qty, rates)["total"])


def net_reward_risk(entry, stop, target, qty, rates=None):
    loss = loss_at_stop(entry, stop, qty, rates)
    return round(gain_at_target(entry, target, qty, rates) / loss, 2) if loss > 0 else 0.0


def max_qty_for_loss(entry, stop, max_loss, rates=None):
    """The most shares whose loss at the stop, charges included, fits in max_loss."""
    per = float(entry) - float(stop)
    if per <= 0 or max_loss <= 0:
        return 0
    lo, hi = 0, int(float(max_loss) / per) + 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if loss_at_stop(entry, stop, mid, rates) <= max_loss + 0.005:
            lo = mid
        else:
            hi = mid - 1
    return lo


# ---------------------------------------------------------------- config and words

def rules(user):
    """IN defaults under the user's config. The _inr limits also appear under the _usd
    names the shared sizing and risk code reads; any _usd values in the file are ignored."""
    c = dict(DEFAULTS)
    c.update({k: v for k, v in (user or {}).items() if not k.endswith("_usd")})
    for k in MONEY_KEYS:
        c[k + "_usd"] = c[k + "_inr"]
    return c


def money(x):
    x = float(x)
    sign = "-" if x < 0 else ""
    return "%sRs %s" % (sign, "{:,.2f}".format(abs(x)))
