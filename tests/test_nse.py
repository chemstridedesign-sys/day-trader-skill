import datetime
import json
import os
import tempfile
import unittest
from decimal import Decimal

from _load import load, ROOT

nse = load("trader-alerts", "nse")
D = Decimal


class Clock(unittest.TestCase):
    def test_ist_is_utc_plus_530_all_year(self):
        for month in (1, 7):
            self.assertEqual(nse.to_local(datetime.datetime(2026, month, 5, 3, 45)),
                             datetime.datetime(2026, month, 5, 9, 15))
        self.assertEqual(nse.to_utc(datetime.datetime(2026, 12, 1, 15, 30)), datetime.datetime(2026, 12, 1, 10, 0))
        self.assertEqual(nse.ts_to_local(1796096700), datetime.datetime(2026, 12, 1, 9, 15))


class Calendar(unittest.TestCase):
    def setUp(self):
        self.cal = nse.load_calendar(nse.CALENDAR_FILE)

    def test_session_and_holidays(self):
        self.assertEqual(nse.session(datetime.date(2026, 12, 1), self.cal),
                         (datetime.time(9, 15), datetime.time(15, 30)))
        self.assertEqual(self.cal["pre_open"], datetime.time(9, 0))
        self.assertIsNone(nse.session(datetime.date(2026, 12, 25), self.cal))
        self.assertIsNone(nse.session(datetime.date(2026, 10, 20), self.cal))   # Dussehra
        self.assertIsNone(nse.session(datetime.date(2026, 12, 5), self.cal))    # Saturday
        self.assertEqual(nse.trading_day(datetime.date(2027, 1, 26), self.cal), (False, "NSE holiday: Republic Day"))
        # a US holiday is an ordinary NSE day
        self.assertIsNotNone(nse.session(datetime.date(2026, 11, 26), self.cal))

    def test_2027_is_not_confirmed(self):
        self.assertTrue(nse.year_confirmed(2026, self.cal))
        self.assertFalse(nse.year_confirmed(2027, self.cal))

    def test_a_user_copy_wins(self):
        with open(nse.CALENDAR_FILE, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc["holidays"]["2026-12-02"] = "my own"
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                os.mkdir("trader")
                with open(os.path.join("trader", "nse-calendar.json"), "w", encoding="utf-8") as fh:
                    json.dump(doc, fh)
                cal = nse.load_calendar()
            finally:
                os.chdir(old)
        self.assertIsNone(nse.session(datetime.date(2026, 12, 2), cal))

    def test_a_broken_file_says_so(self):
        with self.assertRaises(nse.NseError):
            nse.load_calendar(os.path.join(ROOT, "LICENSE"))


class Symbols(unittest.TestCase):
    def test_normalize_and_validate(self):
        for raw, want in (("reliance", "RELIANCE.NS"), ("TCS.NS", "TCS.NS"), ("NSE:INFY", "INFY.NS"),
                          ("M&M.NS", "M&M.NS"), ("bajaj-auto", "BAJAJ-AUTO.NS"), ("360ONE", "360ONE.NS")):
            self.assertEqual(nse.normalize(raw), want)
            self.assertTrue(nse.valid(want), want)
        for bad in ("", "RELIANCE", "A B.NS", "RELIANCE.BO", "../X.NS", "X?Y.NS", "TOOLONGSYMBOL1234.NS"):
            self.assertFalse(nse.valid(bad), bad)

    def test_url_form_and_base(self):
        self.assertEqual(nse.yahoo("M&M.NS"), "M%26M.NS")
        self.assertEqual(nse.yahoo("BAJAJ-AUTO"), "BAJAJ-AUTO.NS")
        self.assertEqual(nse.base("M&M.NS"), "M&M")


class Ticks(unittest.TestCase):
    def test_ladder_edges(self):
        for price, tick in ((50, "0.01"), (249.99, "0.01"), (250, "0.05"), (1000, "0.05"), (1000.1, "0.10"),
                            (5000, "0.10"), (5000.5, "0.50"), (10000, "0.50"), (15000, "1.00"), (25000, "5.00")):
            self.assertEqual(nse.tick_size(price), D(tick), price)

    def test_override_per_symbol(self):
        self.assertEqual(nse.tick_size(1372, "RELIANCE", {"RELIANCE.NS": 0.05}), D("0.05"))
        self.assertEqual(nse.tick_size(1372, "TCS.NS", {"RELIANCE.NS": 0.05}), D("0.10"))

    def test_rounding(self):
        t = D("0.10")
        self.assertEqual(nse.floor_tick("1372.37", t), D("1372.30"))
        self.assertEqual(nse.ceil_tick("1372.31", t), D("1372.40"))
        self.assertEqual(nse.round_tick("1372.35", t), D("1372.40"))
        self.assertEqual(nse.floor_tick(1372.4, t), D("1372.40"))
        self.assertEqual(nse.floor_tick("10003.20", D("1.00")), D("10003.00"))
        self.assertTrue(nse.on_tick("3365.10", t))
        self.assertFalse(nse.on_tick("3365.15", t))


class Costs(unittest.TestCase):
    def test_round_trip_by_hand(self):
        # buy 100 at 500 (50,000), sell 100 at 495 (49,500)
        c = nse.costs(500, 495, 100)
        self.assertEqual(c["brokerage"], 29.85)      # 0.03%: 15.00 + 14.85, both under Rs 20
        self.assertEqual(c["stt"], 12.38)            # 0.025% of the sell
        self.assertEqual(c["exchange"], 3.05)        # 0.00307% of 99,500
        self.assertEqual(c["sebi"], 0.10)
        self.assertEqual(c["stamp"], 1.50)           # 0.003% of the buy
        self.assertEqual(c["gst"], 5.94)             # 18% of 29.85 + 3.055 + 0.0995
        self.assertEqual(c["total"], 52.82)

    def test_brokerage_cap(self):
        self.assertEqual(nse.costs(2000, 2000, 100)["brokerage"], 40.0)

    def test_loss_gain_and_size(self):
        self.assertEqual(nse.loss_at_stop(500, 495, 100), 552.82)
        self.assertLess(nse.gain_at_target(500, 505, 100), 500)
        self.assertLess(nse.net_reward_risk(500, 495, 505, 100), 1.0)
        q = nse.max_qty_for_loss(500, 495, 500)
        self.assertLessEqual(nse.loss_at_stop(500, 495, q), 500)
        self.assertGreater(nse.loss_at_stop(500, 495, q + 1), 500)
        self.assertLess(q, 100)                      # charges buy fewer shares than 500 / 5
        self.assertEqual(nse.max_qty_for_loss(500, 495, 4), 0)

    def test_config_overrides(self):
        r = nse.cost_rates({"costs": {"brokerage_pct": 0, "brokerage_max": 0}})
        self.assertEqual(nse.costs(500, 495, 100, r)["brokerage"], 0)
        with self.assertRaises(nse.NseError):
            nse.cost_rates({"costs": {"brokrage_pct": 1}})
        with self.assertRaises(nse.NseError):
            nse.cost_rates({"costs": {"stt_sell_pct": -1}})


class Rules(unittest.TestCase):
    def test_in_defaults_ignore_usd_limits(self):
        c = nse.rules({"market": "IN", "max_loss_per_trade_usd": 99999, "max_loss_per_trade_inr": 700})
        self.assertEqual(c["max_loss_per_trade_usd"], 700)
        self.assertEqual(c["max_order_usd"], 80000)
        self.assertEqual(c["flat_by"], "15:10")
        self.assertEqual(c["no_entries_after"], "14:45")
        self.assertIs(c["paper"], True)
        self.assertEqual(c["broker"], "kite")


if __name__ == "__main__":
    unittest.main()
