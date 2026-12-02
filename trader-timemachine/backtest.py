#!/usr/bin/env python3
"""Backtest for trader-timemachine: the opening-range breakout on many NSE sessions,
after charges and slippage. Standard library only. NSE only (there is no cost model
for the US market in this repo).

    python3 backtest.py run --symbols RELIANCE,TCS,INFY           # live Yahoo data
    python3 backtest.py run --symbols RELIANCE --offline trader/cache --write
    python3 backtest.py run --watchlist trader/watchlist.json --json

How it works:
  1. For each symbol, 60 days of 5-minute bars (same Yahoo chart as the time
     machine), cached under `trader/cache/<SYM>-60d5m.json` with --cache (or
     read back from there, or any folder, with --offline). Every full session
     (every bar from 9:15 to the flat-by time) in that window is used; past
     closing-auction stocks are handled the same way the time machine handles
     them (--until/flat_by shortens the session so those days still count).
  2. One trade a session, the opening-range breakout: the first bar after the
     opening range to CLOSE beyond it, entered at that close, stop at the
     opening-range midpoint (or the opposite side of the range, or a percent
     of the entry), target at --target-r times the risk. No entry after
     14:45 (or the config's no_entries_after); flat by the flat-by time.
  3. Fills: a stop that gaps through fills at the next bar's open, not the
     stop price; a stop only touched intrabar fills at the stop. Slippage
     (--slippage-ticks, default 1) worsens every fill by that many ticks,
     away from the trader. Position size is the most shares whose loss at
     the stop, round-trip charges included, fits --risk-per-trade (default
     the config's max_loss_per_trade_inr). Charges are nse.costs: STT on the
     sell leg, stamp duty on the buy leg, brokerage, exchange and SEBI fees
     and GST on top, same as the rest of this repo.
  4. A baseline, for comparison: the same entry bar, same stop distance, same
     position sizing, but a coin flip (seeded by --seed) decides long or
     short instead of the breakout direction. If the real rule has no edge
     over this, the rule is not doing anything the direction of the coin
     flip could not have done.
  5. Each symbol's sessions are split, oldest first, into an in-sample part
     (--split, default 70 %) and an out-of-sample part. Any choice of
     --stop-rule, --target-r or --or-minutes should be judged on the
     out-of-sample numbers, not the in-sample ones it was tried against.
  6. Output: win rate, average win and loss after charges, expectancy a
     trade in rupees, max drawdown, a line per symbol, and the baseline for
     the same splits. A line says plainly how many sessions were used and
     warns when that is too few to mean anything (Yahoo's 5-minute bars go
     back about 60 days; --min-sessions, default 20, and --min-trades,
     default 30, set the warning thresholds).

This is a backtest on a stock's own recent bars, not a prediction: it can
only say what the rule would have done on the days it had, after real
charges. Nothing here claims the rule predicts future returns.

Data: the same Yahoo chart endpoint as the time machine (see its docstring).
--offline PATH reads saved chart files instead of the network (a folder of
<SYM>-60d5m.json(.gz), or one file when there is one symbol).
"""

import argparse
import json
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import timemachine as tm  # noqa: E402  (reuses its market, data and tick helpers)

FAR_FUTURE = "9999-12-31"


class BTError(Exception):
    pass


# ---------------------------------------------------------------- symbols

def read_symbols(a):
    import re
    if a.symbols:
        syms = [s for s in re.split(r"[,\s]+", a.symbols.upper()) if s]
    elif a.watchlist:
        if not os.path.exists(a.watchlist):
            raise BTError("no watchlist at %s" % a.watchlist)
        with open(a.watchlist, encoding="utf-8") as fh:
            text = fh.read()
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise BTError("%s is not valid JSON: %s" % (a.watchlist, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        syms = [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
    else:
        raise BTError("give --symbols RELIANCE,TCS,... or --watchlist trader/watchlist.json")
    out = []
    for s in syms:
        s = tm.NSE.normalize(s)
        if not tm.NSE.valid(s):
            raise BTError("not an NSE symbol: %s (use RELIANCE, TCS, M&M)" % s)
        if s not in out:
            out.append(s)
    if not out:
        raise BTError("no symbols to test")
    return out


# ---------------------------------------------------------------- fills, sizing, costs

def worse_buy(price, symbol, ticks):
    """A buy fill `ticks` ticks worse (higher) than `price`, snapped to the tick grid."""
    tick = tm.NSE.tick_size(price, symbol, tm.TICKS)
    return float(tm.NSE.ceil_tick(price + ticks * float(tick), tick))


def worse_sell(price, symbol, ticks):
    """A sell fill `ticks` ticks worse (lower) than `price`, snapped to the tick grid."""
    tick = tm.NSE.tick_size(price, symbol, tm.TICKS)
    return float(tm.NSE.floor_tick(price - ticks * float(tick), tick))


def enter_fill(price, side, symbol, ticks):
    return worse_buy(price, symbol, ticks) if side == "buy" else worse_sell(price, symbol, ticks)


def exit_fill(price, side, symbol, ticks):
    """Closing a buy is a sell; closing a sell (short) is a buy."""
    return worse_sell(price, symbol, ticks) if side == "buy" else worse_buy(price, symbol, ticks)


def trade_costs(entry, exit_, qty, side, rates):
    """nse.costs() wants (buy_price, sell_price): whichever leg opened the trade is the
    buy for a long, the sell for a short."""
    buy_price, sell_price = (entry, exit_) if side == "buy" else (exit_, entry)
    return tm.NSE.costs(buy_price, sell_price, qty, rates)


def loss_at_stop(entry, stop, qty, side, rates):
    gross = (entry - stop) * qty if side == "buy" else (stop - entry) * qty
    return gross + trade_costs(entry, stop, qty, side, rates)["total"]


def max_qty(entry, stop, side, max_loss, rates):
    """The most shares whose loss at the stop, charges included, fits max_loss."""
    per = (entry - stop) if side == "buy" else (stop - entry)
    if per <= 0 or max_loss <= 0:
        return 0
    lo, hi = 0, int(max_loss / per) + 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if loss_at_stop(entry, stop, mid, side, rates) <= max_loss + 0.005:
            lo = mid
        else:
            hi = mid - 1
    return lo


# ---------------------------------------------------------------- the trade

def simulate_trade(D, kk, last, oh, ol, side, symbol, rule, slip_ticks, max_loss, rates):
    """One ORB-shaped trade from bar kk (the entry) to bar `last` (flat), long or short.
    Stop checked before target; a bar whose open is already through the stop fills at
    that open (the gap), not at the stop. None when the risk or the size is zero."""
    long = side == "buy"
    entry = enter_fill(D[kk]["c"], side, symbol, slip_ticks)
    stop = tm.rule_stop(rule, oh, ol, entry, long)
    risk = (entry - stop) if long else (stop - entry)
    if risk <= 0:
        return None
    qty = max_qty(entry, stop, side, max_loss, rates)
    if qty <= 0:
        return None
    target = tm.snap(entry + rule["target_r"] * risk if long else entry - rule["target_r"] * risk,
                     entry, symbol, "near")
    outcome, raw = None, None
    for b in D[kk + 1:last + 1]:
        if long:
            if b["o"] <= stop:
                outcome, raw = "stop", b["o"]
            elif b["l"] <= stop:
                outcome, raw = "stop", stop
            elif b["h"] >= target:
                outcome, raw = "target", target
        else:
            if b["o"] >= stop:
                outcome, raw = "stop", b["o"]
            elif b["h"] >= stop:
                outcome, raw = "stop", stop
            elif b["l"] <= target:
                outcome, raw = "target", target
        if outcome:
            break
    if outcome is None:
        outcome, raw = "flat", D[last]["c"]
    out = exit_fill(raw, side, symbol, slip_ticks)
    charges = trade_costs(entry, out, qty, side, rates)["total"]
    gross = (out - entry) * qty if long else (entry - out) * qty
    return {"side": side, "entry": entry, "stop": stop, "target": target, "exit": out,
            "outcome": outcome, "qty": qty, "charges": round(charges, 2), "pnl": round(gross - charges, 2)}


def run_session(D, rule, last, k_max, symbol, slip_ticks, max_loss, rates, rng):
    """The real long ORB trade for one session, and a same-bar, same-risk baseline
    trade whose direction is a coin flip. (None, None) when the rule never triggers."""
    n = rule["or_minutes"] // 5
    oh, ol = tm.opening_range(D, n)
    kk = next((i for i in range(n, min(last, k_max) + 1) if D[i]["c"] > oh), None)
    if kk is None:
        return None, None
    real = simulate_trade(D, kk, last, oh, ol, "buy", symbol, rule, slip_ticks, max_loss, rates)
    base_side = "buy" if rng.random() < 0.5 else "sell"
    base = simulate_trade(D, kk, last, oh, ol, base_side, symbol, rule, slip_ticks, max_loss, rates)
    return real, base


# ---------------------------------------------------------------- aggregation

def metrics(trades):
    if not trades:
        return None
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    cum = peak = dd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return {
        "trades": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(trades), 4),
        "avg_win": round(statistics.mean(wins), 2) if wins else None,
        "avg_loss": round(statistics.mean(losses), 2) if losses else None,
        "expectancy": round(statistics.mean(pnls), 2),
        "total_pnl": round(sum(pnls), 2),
        "max_drawdown": round(dd, 2),
    }


def split_index(n, split):
    return max(0, min(n, int(round(n * split))))


def process_symbol(symbol, text, source, rule, params, rates, now_utc):
    result = tm.chart_result(text, symbol)
    meta, bars, dropped = tm.parse_bars(result, now_utc)
    days = tm.split_sessions(bars)
    sessions, short = tm.full_sessions(days, FAR_FUTURE)
    last = tm.SESSION_BARS - 1
    k_max = min(last, (params["no_entries_after"] - tm.OPEN_MIN) // 5 - 1)
    rng = random.Random(params["seed"] ^ hash(symbol) & 0xFFFFFFFF)
    rule = dict(rule, symbol=symbol)
    cut = split_index(len(sessions), params["split"])
    real_in, real_out, base_in, base_out, fired = [], [], [], [], 0
    for i, (d, D) in enumerate(sessions):
        real, base = run_session(D, rule, last, k_max, symbol, params["slip_ticks"],
                                 params["max_loss"], rates, rng)
        if real is None and base is None:
            continue
        fired += 1
        seg_real = real_in if i < cut else real_out
        seg_base = base_in if i < cut else base_out
        if real is not None:
            seg_real.append(dict(real, date=d, symbol=symbol))
        if base is not None:
            seg_base.append(dict(base, date=d, symbol=symbol))
    return {
        "symbol": symbol, "sessions": len(sessions), "short_sessions_left_out": len(short),
        "triggered": fired, "in_sample_sessions": cut, "out_of_sample_sessions": len(sessions) - cut,
        "real_in": real_in, "real_out": real_out, "base_in": base_in, "base_out": base_out,
        "last_bar": "%s %s" % (bars[-1]["date"], bars[-1]["start"]) if bars else None,
        "source": source,
    }


# ---------------------------------------------------------------- the run

def build_rule(a):
    rule = {"setup": "orb", "or_minutes": a.or_minutes, "stop_rule": a.stop_rule, "target_r": a.target_r}
    if a.stop_rule == "pct":
        if a.stop_pct is None:
            raise BTError("--stop-rule pct needs --stop-pct")
        rule["stop_pct"] = a.stop_pct
    elif a.stop_rule not in ("or_mid", "or_low", "or_high"):
        raise BTError("--stop-rule must be or_mid, or_low, or_high or pct")
    return rule


def read_config(path):
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise BTError("%s is not valid JSON: %s" % (path, e))
        return doc if isinstance(doc, dict) else {}
    return {}


def backtest(symbols, texts, sources, now_utc, a):
    if a.or_minutes < 5 or a.or_minutes % 5:
        raise BTError("--or-minutes must be a multiple of 5")
    if not 0 < a.split < 1:
        raise BTError("--split must be between 0 and 1")
    if a.slippage_ticks < 0:
        raise BTError("--slippage-ticks cannot be negative")
    cfg = read_config(a.config)
    tm.set_in_window(a.until, None, a.config)
    rates = tm.NSE.cost_rates(cfg)
    no_entries_after = tm.parse_clock(cfg.get("no_entries_after") or tm.NSE.DEFAULTS["no_entries_after"],
                                      "no_entries_after")
    max_loss = a.risk_per_trade if a.risk_per_trade is not None else \
        float(cfg.get("max_loss_per_trade_inr", tm.NSE.DEFAULTS["max_loss_per_trade_inr"]))
    rule = build_rule(a)
    params = {"no_entries_after": no_entries_after, "seed": a.seed, "split": a.split,
             "slip_ticks": a.slippage_ticks, "max_loss": max_loss}
    by_symbol = []
    for sym, text, source in zip(symbols, texts, sources):
        by_symbol.append(process_symbol(sym, text, source, rule, params, rates, now_utc))

    def combine(key):
        return [t for s in by_symbol for t in s[key]]

    real_in, real_out = combine("real_in"), combine("real_out")
    base_in, base_out = combine("base_in"), combine("base_out")
    warnings = []
    thin = [s["symbol"] for s in by_symbol if s["sessions"] < a.min_sessions]
    if thin:
        warnings.append("fewer than %d full sessions for %s: this is too little history to judge a rule on"
                        % (a.min_sessions, ", ".join(thin)))
    for name, trades in (("in-sample", real_in), ("out-of-sample", real_out)):
        if len(trades) < a.min_trades:
            warnings.append("only %d %s trade(s) (fewer than %d): the sample is too small to mean anything"
                            % (len(trades), name, a.min_trades))
    return {
        "created_by": "trader-timemachine/backtest",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "market": "IN", "currency": "INR",
        "rule": rule, "risk_per_trade_inr": max_loss, "slippage_ticks": a.slippage_ticks,
        "no_entries_after": tm.clock24(no_entries_after), "flat_by": tm.clock24(tm.CLOSE_MIN),
        "split": a.split, "symbols": by_symbol,
        "in_sample": {"real": metrics(real_in), "baseline": metrics(base_in), "trades": real_in},
        "out_of_sample": {"real": metrics(real_out), "baseline": metrics(base_out), "trades": real_out},
        "warnings": warnings,
        "note": "A backtest on each stock's own recent 5-minute bars, after real intraday charges. "
                "It is not a prediction, and it does not claim the rule predicts future returns.",
    }


# ---------------------------------------------------------------- output

def rupees(x):
    if x is None:
        return "n/a"
    sign = "-" if x < 0 else ""
    return "%sRs %s" % (sign, "{:,.2f}".format(abs(x)))


def seg_lines(name, seg):
    m, b = seg["real"], seg["baseline"]
    if not m:
        return ["  %s: no trades triggered." % name]
    lines = ["  %s (%d trades): win rate %.0f %%, avg win %s, avg loss %s, expectancy %s a trade, "
             "max drawdown %s." % (name, m["trades"], 100 * m["win_rate"], rupees(m["avg_win"]),
                                   rupees(m["avg_loss"]), rupees(m["expectancy"]), rupees(m["max_drawdown"]))]
    if b:
        lines.append("    random-direction baseline, same bars and sizing: win rate %.0f %%, expectancy %s a "
                     "trade." % (100 * b["win_rate"], rupees(b["expectancy"])))
    return lines


def report(doc):
    r = doc["rule"]
    stop_words = {"or_mid": "opening-range midpoint", "or_low": "opening-range low",
                  "or_high": "opening-range high"}.get(r["stop_rule"], "%.2f %% from the entry" % r.get("stop_pct", 0))
    lines = [
        "Opening-range breakout, %d-minute range, stop at the %s, %gR target. No entry after %s, flat by %s. "
        "Risk %s a trade, %d tick(s) of slippage." % (r["or_minutes"], stop_words, r["target_r"],
            doc["no_entries_after"], doc["flat_by"], rupees(doc["risk_per_trade_inr"]), doc["slippage_ticks"]),
        "",
    ]
    for s in doc["symbols"]:
        lines.append("%s: %d full session(s) (%d short session(s) left out), %d trade(s) triggered "
                     "(%d in-sample, %d out-of-sample)." % (s["symbol"], s["sessions"],
                         s["short_sessions_left_out"], s["triggered"], s["in_sample_sessions"],
                         s["out_of_sample_sessions"]))
    lines.append("")
    lines.append("In-sample (the %.0f %% of sessions used to try the rule):" % (100 * doc["split"]))
    lines += seg_lines("real", doc["in_sample"])
    lines.append("")
    lines.append("Out-of-sample (the rest, never used to pick or_minutes, target_r or stop_rule):")
    lines += seg_lines("real", doc["out_of_sample"])
    lines.append("")
    out_m = doc["out_of_sample"]["real"]
    out_b = doc["out_of_sample"]["baseline"]
    if out_m and out_b:
        if out_m["expectancy"] > out_b["expectancy"] + 0.005 and out_m["expectancy"] > 0:
            lines.append("Verdict: the rule beat both zero and the random-direction baseline out-of-sample.")
        elif out_m["expectancy"] <= 0:
            lines.append("Verdict: no edge after charges out-of-sample. The rule lost money, or broke even, "
                         "on the sessions it was not tried against.")
        else:
            lines.append("Verdict: the rule made money out-of-sample but did not clearly beat the "
                         "random-direction baseline. That is consistent with no edge, luck included.")
    elif out_m:
        lines.append("Verdict: too few baseline trades out-of-sample to compare against.")
    else:
        lines.append("Verdict: the rule never triggered out-of-sample; nothing to judge.")
    lines.append("")
    for w in doc["warnings"]:
        lines.append("Note: " + w + ".")
    lines.append(doc["note"])
    return lines


# ---------------------------------------------------------------- commands

def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")


def cache_path(cache_dir, symbol):
    return os.path.join(cache_dir, "%s-60d5m.json" % symbol.upper())


def load_texts(symbols, a):
    texts, sources = [], []
    for i, sym in enumerate(symbols):
        if a.offline:
            texts.append(tm.read_offline(a.offline, sym))
            sources.append("offline")
            continue
        path = cache_path(a.cache, sym) if a.cache else None
        if path and os.path.exists(path) and not a.refresh:
            with open(path, encoding="utf-8") as fh:
                texts.append(fh.read())
            sources.append("cache")
            continue
        if i and not a.offline:
            tm._sleep(tm.PAUSE)
        text = tm.fetch_chart(sym)
        texts.append(text)
        sources.append("yahoo")
        if path:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
    return texts, sources


def cmd_run(a):
    tm.use_market("IN")
    symbols = read_symbols(a)
    now = tm.parse_now(a.now)
    texts, sources = load_texts(symbols, a)
    doc = backtest(symbols, texts, sources, now, a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        print(json.dumps(doc, indent=2))
    else:
        print("\n".join(report(doc)))
        if a.write:
            print("Wrote %s." % a.write)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Backtest the opening-range breakout on NSE sessions "
                                              "(trader-timemachine/backtest.py).")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run", help="backtest one strategy across sessions")
    p.add_argument("--symbols", help="comma or space separated, e.g. RELIANCE,TCS,INFY")
    p.add_argument("--watchlist", help="or read symbols from trader/watchlist.json")
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--stop-rule", default="or_mid", choices=["or_mid", "or_low", "or_high", "pct"])
    p.add_argument("--stop-pct", type=float, help="risk as a percent of the entry, for --stop-rule pct")
    p.add_argument("--target-r", type=float, default=1.5)
    p.add_argument("--risk-per-trade", type=float, help="rupees; default the config's max_loss_per_trade_inr")
    p.add_argument("--slippage-ticks", type=int, default=1)
    p.add_argument("--split", type=float, default=0.7, help="the in-sample fraction of sessions, oldest first")
    p.add_argument("--seed", type=int, default=19)
    p.add_argument("--min-sessions", type=int, default=20)
    p.add_argument("--min-trades", type=int, default=30)
    p.add_argument("--until", help="end sessions at this time (default the config's flat_by, else 15:10)")
    p.add_argument("--offline", metavar="PATH", help="a saved chart file, or a folder of them, no network")
    p.add_argument("--cache", default="trader/cache", help="cache fetched charts here (empty string to disable)")
    p.add_argument("--refresh", action="store_true", help="ignore the cache and fetch again")
    p.add_argument("--now", help='pretend it is this time ("2026-12-01 15:40" IST, or ISO with Z)')
    p.add_argument("--config", default="trader/config.json")
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/backtest.json", metavar="PATH")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"run": cmd_run}[a.cmd](a)
    except (BTError, tm.TMError) as e:
        print("backtest.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
