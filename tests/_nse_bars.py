"""Synthetic NSE 5-minute charts for the offline IN tests. Not market data."""

import datetime
import json

EPOCH = datetime.datetime(1970, 1, 1)
IST = datetime.timedelta(hours=5, minutes=30)


def ts(day, minute_of_day):
    local = datetime.datetime.combine(day, datetime.time(0, 0)) + datetime.timedelta(minutes=minute_of_day)
    return int((local - IST - EPOCH).total_seconds())


def weekdays(end, n):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= datetime.timedelta(days=1)
    return out[::-1]


def chart(symbol, days, bars_per_day=75):
    """Every day: range 999.00 to 1001.00, a close above it on the 10:10 bar, then a drift.
    bars_per_day 72 stops at 15:15, as a closing-auction stock does."""
    t, o, h, lo, c, v = [], [], [], [], [], []
    for n, day in enumerate(days):
        prev = 1000.0
        for i in range(bars_per_day):
            if i < 3:
                close = 1000.0 + (0.5 if i == 1 else -0.5)
                high, low = 1001.0, 999.0
            elif i < 11:
                close, high, low = 1000.4, 1000.8, 1000.0
            else:
                close = 1002.0 + ((i + n) % 5 - 2) * 0.7
                high, low = close + 0.9, close - 0.9
            t.append(ts(day, 9 * 60 + 15 + 5 * i))
            o.append(prev)
            h.append(max(high, prev))
            lo.append(min(low, prev))
            c.append(close)
            v.append(1000)
            prev = close
    return json.dumps({"chart": {"result": [{"meta": {"symbol": symbol, "dataGranularity": "5m"}, "timestamp": t,
                      "indicators": {"quote": [{"open": o, "high": h, "low": lo, "close": c, "volume": v}]}}]}})
