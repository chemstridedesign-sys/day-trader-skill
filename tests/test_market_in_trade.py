"""IN market: entry timer, exit planner and time machine on synthetic NSE bars."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load
import _nse_bars

entry = load("trader-entry", "entry")
exit_ = load("trader-exit", "exit")
tm = load("trader-timemachine", "timemachine")
TODAY = datetime.date(2026, 12, 1)


class InTrader(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        self.config({"market": "IN"})

    def tearDown(self):
        for mod in (entry, exit_, tm):
            mod.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def config(self, doc):
        with open("trader/config.json", "w") as fh:
            json.dump(doc, fh)

    def save(self, name, text):
        with open(name, "w") as fh:
            fh.write(text)

    def run_(self, mod, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def read(self, path):
        with open(path) as fh:
            return json.load(fh)


class Entry(InTrader):
    def test_trigger_on_the_ist_session(self):
        self.save("M&M.NS.json", _nse_bars.chart("M&M.NS", [TODAY]))
        code, out, err = self.run_(entry, ["check", "M&M", "--offline", "M&M.NS.json",
                                           "--now", "2026-12-01 10:15", "--write"])
        self.assertEqual(code, 0, err)
        doc = self.read("trader/entry.json")
        self.assertEqual((doc["symbol"], doc["time"], doc["bar_index"]), ("M&M.NS", "10:15 AM", 11))
        self.assertEqual((doc["market"], doc["currency"]), ("IN", "INR"))
        self.assertEqual(doc["opening_range"], {"high": 1001.0, "low": 999.0, "minutes": 15})
        self.assertIn("IST", out)
        self.assertIn("Opening range 9:15-9:30: high Rs 1001.00", out)
        self.assertNotIn("$", out)

    def test_session_and_cutoffs(self):
        entry.use_market("IN")
        chart = entry.parse_chart(_nse_bars.chart("TCS.NS", [TODAY]), "TCS.NS")
        cfg = entry.read_config("trader/config.json")
        self.assertEqual(cfg, {"no_entries_before": "09:30", "no_entries_after": "14:45"})
        before = entry.evaluate(chart, entry.parse_now("2026-12-01 09:05"), cfg=cfg)
        self.assertEqual((before["phase"], before["opens"], before["closes"]), ("pre-open", "09:15", "15:30"))
        self.assertIn("the NSE opens at 9:15", before["reason"])
        holiday = entry.evaluate(chart, entry.parse_now("2026-12-25 10:00"), cfg=cfg)
        self.assertIn("NSE is closed today (NSE holiday: Christmas)", holiday["reason"])
        self.assertEqual(holiday["next_open"], "2026-12-28 09:15")
        late = entry.evaluate(chart, entry.parse_now("2026-12-01 15:00"), setup="level", level=5000.0, cfg=cfg)
        self.assertEqual(late["status"], "expired")
        full = entry.evaluate(chart, entry.parse_now("2026-12-01 15:40"), cfg=cfg)
        self.assertEqual(full["bars_closed"], 75)


class Exit(InTrader):
    def plan(self, *extra):
        argv = ["plan", "--symbol", "RELIANCE", "--entry", "1388.00", "--or-high", "1387.10",
                "--or-low", "1381.20", "--date", "2026-12-01", "--time", "10:15 AM",
                "--now", "2026-12-01 10:16", "--write"] + list(extra)
        code, out, err = self.run_(exit_, argv)
        self.assertEqual(code, 0, err)
        return self.read("trader/plan.json"), out

    def test_stop_and_target_land_on_the_tick(self):
        p, out = self.plan("--target", "1.5R")
        self.assertEqual(p["symbol"], "RELIANCE.NS")
        self.assertEqual(p["tick"], 0.1)
        self.assertEqual(p["stop"], 1384.1)          # (1387.10 + 1381.20) / 2 = 1384.15, down
        self.assertEqual(p["target"], 1393.9)        # 1388 + 1.5 x 3.9 = 1393.85, nearest
        self.assertEqual(p["flat_by"], "15:10")
        self.assertIn("rounded down to the Rs 0.10 tick", out)
        self.assertIn("15:10 IST", out)

    def test_tick_override_and_late_flat_by(self):
        self.config({"market": "IN", "tick_sizes": {"RELIANCE": 0.5}, "flat_by": "15:20"})
        p, out = self.plan()
        self.assertEqual(p["stop"], 1384.0)
        self.assertIn("late for NSE", out)

    def test_us_rounding_is_unchanged(self):
        self.config({})
        p, out = self.plan()
        self.assertEqual((p["symbol"], p["stop"], p["flat_by"]), ("RELIANCE", 1384.15, "15:55"))
        self.assertNotIn("tick", p)


class TimeMachine(InTrader):
    def write_plan(self, **over):
        p = {"symbol": "TCS.NS", "side": "buy", "date": "2026-12-01", "setup": "orb", "entry": 1001.35,
             "entry_time": "10:15 AM", "entry_bar": 11, "stop": 1000.0, "target": 1004.05,
             "stop_rule": "or_mid", "opening_range": {"minutes": 15}, "interval": "5m", "flat_by": "15:10"}
        p.update(over)
        self.save("trader/plan.json", json.dumps(p))

    def run_tm(self, bars_per_day, *extra):
        days = _nse_bars.weekdays(TODAY, 31)
        self.save("chart.json", _nse_bars.chart("TCS.NS", days, bars_per_day))
        return self.run_(tm, ["run", "--offline", "chart.json", "--now", "2026-12-01 15:40",
                              "--replays", "200", "--write"] + list(extra))

    def test_auction_stocks_still_have_full_sessions(self):
        self.write_plan()
        code, out, err = self.run_tm(72)             # no bars after 15:15
        self.assertEqual(code, 0, err)
        mc = self.read("trader/timemachine.json")["mc"]
        self.assertEqual((mc["until"], mc["pool_sessions"], mc["bars_left"]), ("15:10", 30, 59))
        self.assertIn("10:15 AM to 3:10 PM", out)
        self.assertIn("before intraday charges", out)

    def test_bar_counts_per_session(self):
        for flat_by, bars_left in (("15:15", 60), ("15:30", 63)):
            self.write_plan(flat_by=flat_by)
            code, _, err = self.run_tm(75)
            self.assertEqual(code, 0, err)
            self.assertEqual(self.read("trader/timemachine.json")["mc"]["bars_left"], bars_left)
        code, _, err = self.run_tm(72)               # ends 15:30, bars stop at 15:15
        self.assertEqual(code, 1)
        self.assertIn("closing auction", err)

    def test_history_targets_land_on_the_tick(self):
        self.write_plan()
        self.run_tm(72)
        trades = self.read("trader/timemachine.json")["history"]["trades"]
        self.assertTrue(trades)
        for t in trades:
            for price in (t["stop"], t["target"]):
                self.assertAlmostEqual(price * 10, round(price * 10), places=6)

    def test_us_session_is_restored(self):
        tm.use_market("IN")
        self.assertEqual((tm.SESSION_BARS, tm.OPEN_MIN, tm.CLOSE_MIN), (75, 555, 930))
        tm.use_market("US")
        self.assertEqual((tm.SESSION_BARS, tm.OPEN_MIN, tm.CLOSE_MIN), (78, 570, 960))


if __name__ == "__main__":
    unittest.main()
