"""The backtester (trader-timemachine/backtest.py) on synthetic NSE bars."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load
import _nse_bars

bt = load("trader-timemachine", "backtest")
tm = load("trader-timemachine", "timemachine")
TODAY = datetime.date(2026, 12, 1)


class BTCase(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        self.config({"market": "IN"})

    def tearDown(self):
        tm.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def config(self, doc):
        with open("trader/config.json", "w") as fh:
            json.dump(doc, fh)

    def chart(self, symbol, n_days=40, bars_per_day=75):
        days = _nse_bars.weekdays(TODAY, n_days)
        with open("%s-60d5m.json" % symbol.upper(), "w") as fh:
            fh.write(_nse_bars.chart(symbol, days, bars_per_day))

    def read(self, path):
        with open(path) as fh:
            return json.load(fh)

    def run_(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bt.main(argv)
        return code, out.getvalue(), err.getvalue()


class Run(BTCase):
    def test_full_sessions_and_trades(self):
        self.chart("RELIANCE.NS", 40, 75)
        code, out, err = self.run_(["run", "--symbols", "RELIANCE", "--offline", ".",
                                    "--now", "2026-12-01 15:40", "--write"])
        self.assertEqual(code, 0, err)
        doc = self.read("trader/backtest.json")
        s = doc["symbols"][0]
        self.assertEqual(s["symbol"], "RELIANCE.NS")
        self.assertEqual(s["sessions"], 40)
        self.assertEqual(s["short_sessions_left_out"], 0)
        self.assertEqual((s["in_sample_sessions"], s["out_of_sample_sessions"]), (28, 12))
        self.assertTrue(doc["in_sample"]["real"]["trades"] > 0)
        self.assertIn("In-sample", out)
        self.assertIn("Out-of-sample", out)
        self.assertIn("Verdict", out)

    def test_closing_auction_sessions_still_count(self):
        self.chart("TCS.NS", 40, 72)  # no bars after 15:15
        code, out, err = self.run_(["run", "--symbols", "TCS", "--offline", ".",
                                    "--now", "2026-12-01 15:40"])
        self.assertEqual(code, 0, err)
        self.assertIn("TCS.NS: 40 full session(s) (0 short session(s) left out)", out)

    def test_stops_and_targets_land_on_the_tick(self):
        self.chart("RELIANCE.NS", 40, 75)
        code, _, err = self.run_(["run", "--symbols", "RELIANCE", "--offline", ".",
                                 "--now", "2026-12-01 15:40", "--write"])
        self.assertEqual(code, 0, err)
        doc = self.read("trader/backtest.json")
        trades = doc["in_sample"]["trades"] + doc["out_of_sample"]["trades"]
        self.assertTrue(trades)
        tm.use_market("IN")
        for t in trades:
            for price in (t["stop"], t["target"], t["entry"], t["exit"]):
                tick = tm.NSE.tick_size(price, "RELIANCE.NS", None)
                self.assertTrue(tm.NSE.on_tick(price, tick), "%s not on the %s tick" % (price, tick))
        tm.use_market("US")

    def test_gap_through_stop_fills_at_the_open_not_the_stop(self):
        tm.use_market("IN")
        oh, ol = 1001.0, 999.0
        entry = bt.enter_fill(1001.4, "buy", "RELIANCE.NS", 0)
        rule = {"stop_rule": "or_mid", "symbol": "RELIANCE.NS", "target_r": 1.0}
        stop = tm.rule_stop(rule, oh, ol, entry, True)
        D0 = {"o": 1000.0, "h": 1001.5, "l": 1000.0, "c": 1001.4}
        D1 = {"o": stop - 5.0, "h": stop - 4.0, "l": stop - 6.0, "c": stop - 4.5}
        trade = bt.simulate_trade([D0, D1], 0, 1, oh, ol, "buy", "RELIANCE.NS", rule, 0, 500, bt.tm.NSE.COSTS)
        tm.use_market("US")
        self.assertIsNotNone(trade)
        self.assertEqual(trade["outcome"], "stop")
        self.assertLess(trade["exit"], stop)  # the gap, worse than the stop price

    def test_sample_too_small_warning(self):
        self.chart("RELIANCE.NS", 5, 75)
        code, out, err = self.run_(["run", "--symbols", "RELIANCE", "--offline", ".",
                                    "--now", "2026-12-01 15:40"])
        self.assertEqual(code, 0, err)
        self.assertIn("too little history", out)

    def test_max_drawdown_is_the_worst_peak_to_trough_dip(self):
        trades = [{"pnl": 100.0}, {"pnl": -300.0}, {"pnl": -50.0}, {"pnl": 400.0}]
        m = bt.metrics(trades)
        self.assertEqual(m["max_drawdown"], -350.0)

    def test_random_baseline_uses_the_same_bars_and_sizing(self):
        self.chart("RELIANCE.NS", 40, 75)
        code, _, err = self.run_(["run", "--symbols", "RELIANCE", "--offline", ".",
                                 "--now", "2026-12-01 15:40", "--seed", "7", "--write"])
        self.assertEqual(code, 0, err)
        doc = self.read("trader/backtest.json")
        base = doc["in_sample"]["baseline"]
        self.assertIsNotNone(base)
        self.assertTrue(base["trades"] > 0)

    def test_stop_rule_pct_needs_stop_pct(self):
        self.chart("RELIANCE.NS", 40, 75)
        code, _, err = self.run_(["run", "--symbols", "RELIANCE", "--offline", ".",
                                 "--stop-rule", "pct", "--now", "2026-12-01 15:40"])
        self.assertEqual(code, 1)
        self.assertIn("needs --stop-pct", err)

    def test_no_symbols_is_an_error(self):
        code, _, err = self.run_(["run", "--now", "2026-12-01 15:40"])
        self.assertEqual(code, 1)
        self.assertIn("--symbols", err)


if __name__ == "__main__":
    unittest.main()
