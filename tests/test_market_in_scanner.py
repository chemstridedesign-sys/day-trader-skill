import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

scan = load("trader-scanner", "scan")
LIST = os.path.join(FIX, "trader-scanner", "nse")
NOW = "2026-12-01 08:00"


def spark(rows):
    """{SYM: (price, volume)} -> a Yahoo spark answer with 40 rising daily closes ending at price."""
    days = []
    d = datetime.date(2026, 11, 30)
    while len(days) < 40:
        if d.weekday() < 5:
            days.append(d)
        d -= datetime.timedelta(days=1)
    days.reverse()
    ts = [int((datetime.datetime.combine(x, datetime.time(9, 15)) - datetime.timedelta(hours=5, minutes=30)
               - datetime.datetime(1970, 1, 1)).total_seconds()) for x in days]
    out = []
    for sym, (price, vol) in rows.items():
        closes = [price * (0.9 + 0.1 * i / 39.0) for i in range(40)]
        out.append({"symbol": sym, "response": [{"meta": {"symbol": sym, "regularMarketPrice": price,
                    "regularMarketVolume": vol}, "timestamp": ts, "indicators": {"quote": [{"close": closes}]}}]})
    return {"spark": {"result": out, "error": None}}


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = scan.main(argv)
    return code, out.getvalue(), err.getvalue()


class India(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        self.config({"market": "IN"})

    def tearDown(self):
        scan.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def config(self, doc):
        with open("trader/config.json", "w") as fh:
            json.dump(doc, fh)

    def test_universe_keeps_eq_series(self):
        code, out, err = run(["universe", "--offline", LIST])
        self.assertEqual(code, 0, err)
        with open("trader/universe.txt") as fh:
            syms = [ln.split("|")[0] for ln in fh.read().split("\n") if ln]
        self.assertEqual(syms, ["20MICRONS.NS", "360ONE.NS", "BAJAJ-AUTO.NS", "M&M.NS", "RELIANCE.NS", "TCS.NS"])
        self.assertIn("1 series BE (not intraday)", out)

    def test_a_block_page_is_not_a_list(self):
        scan.use_market("IN")
        with self.assertRaises(scan.ScanError):
            scan.build_universe_in("<html>Access Denied</html>")

    def test_download_falls_back_to_the_cache(self):
        scan.use_market("IN")

        def refused():
            raise scan.ScanError("NSE did not send EQUITY_L.csv after 3 tries (HTTP 403)")
        real, scan.nse_download = scan.nse_download, refused
        try:
            with self.assertRaises(scan.ScanError):
                scan.nse_list("trader/cache/EQUITY_L.csv")
            os.makedirs("trader/cache")
            with open("trader/cache/EQUITY_L.csv", "w") as fh:
                fh.write("SYMBOL,x\n")
            later = os.path.getmtime("trader/cache/EQUITY_L.csv") + 3 * 86400
            text, source = scan.nse_list("trader/cache/EQUITY_L.csv", now=later)
        finally:
            scan.nse_download = real
        self.assertEqual(text, "SYMBOL,x\n")
        self.assertIn("OLD cached copy", source)
        self.assertIn("HTTP 403", source)

    def test_symbols_in_yahoo_urls(self):
        scan.use_market("IN")
        self.assertEqual(scan.to_yahoo("M&M.NS"), "M&M.NS")
        self.assertIn("symbols=M%26M.NS,BAJAJ-AUTO.NS&range", scan.spark_path(["M&M.NS", "BAJAJ-AUTO.NS"], "3mo", "1d"))
        self.assertIn("/chart/M%26M.NS?", scan.chart_path("M&M.NS", "1d", "5m"))
        got = scan.parse_spark(spark({"BAJAJ-AUTO.NS": (100.0, 10)}))
        self.assertEqual(list(got), ["BAJAJ-AUTO.NS"])
        scan.use_market("US")
        self.assertEqual(scan.to_yahoo("BRK.B"), "BRK-B")
        self.assertEqual(scan.from_yahoo("BRK-B"), "BRK.B")

    def test_rupee_liquidity_filter(self):
        with open("quotes.json", "w") as fh:
            json.dump(spark({"RELIANCE.NS": (1372.3, 12000000),     # Rs 1,647 crore: in
                             "20MICRONS.NS": (200.0, 100000),       # Rs 2 crore: too thin
                             "SMALL.NS": (20.0, 90000000),          # under Rs 50
                             "TCS.NS": (3000.0, 400000)}), fh)      # Rs 120 crore: in
        code, out, err = run(["daily", "--offline", "quotes.json", "--now", NOW])
        self.assertEqual(code, 0, err)
        with open("trader/watchlist.json") as fh:
            doc = json.load(fh)
        self.assertEqual([h["symbol"] for h in doc["hits"]], ["RELIANCE.NS", "TCS.NS"])
        self.assertEqual((doc["market"], doc["currency"]), ("IN", "INR"))
        self.assertEqual(doc["filters"], {"min_price": 50, "min_volume": 0, "min_traded_value": 100000000})
        self.assertIn("Rs 50+ and Rs 100,000,000.00+ traded", out)
        self.assertIn("IST", out)
        self.assertNotIn("$", out)

        # thresholds come from the config
        self.config({"market": "IN", "min_price_inr": 10, "min_traded_value_inr": 10000000})
        run(["daily", "--offline", "quotes.json", "--now", NOW])
        with open("trader/watchlist.json") as fh:
            self.assertEqual(len(json.load(fh)["hits"]), 4)

    def test_a_us_universe_file_is_refused(self):
        with open("trader/universe.txt", "w") as fh:
            fh.write("AAPL|Apple\n")
        code, _, err = run(["daily", "--now", NOW])
        self.assertEqual(code, 1)
        self.assertIn("not an NSE universe", err)

    def test_opening_range_runs_on_the_ist_session(self):
        scan.use_market("IN")
        day, cutoff = scan.orb_window(scan.parse_now("2026-12-01 10:00"), None, 15, datetime.time(14, 45))
        self.assertEqual((day, cutoff), (datetime.date(2026, 12, 1), datetime.datetime(2026, 12, 1, 10, 0)))
        self.assertEqual(scan.slot(day, 0), datetime.datetime(2026, 12, 1, 9, 15))
        with self.assertRaisesRegex(scan.ScanError, "IST: the 15-minute opening range runs 9:15 to 9:30 AM"):
            scan.orb_window(scan.parse_now("2026-12-01 09:25"), None, 15, datetime.time(14, 45))
        with self.assertRaisesRegex(scan.ScanError, "NSE holiday: Christmas"):
            scan.orb_window(scan.parse_now("2026-12-25 10:00"), None, 15, datetime.time(14, 45))

    def test_orb_hit_on_nse_bars(self):
        start = datetime.datetime(2026, 12, 1, 3, 45)   # 9:15 IST in UTC
        ts = [int((start + datetime.timedelta(minutes=5 * i) - datetime.datetime(1970, 1, 1)).total_seconds())
              for i in range(5)]
        closes = [100.0, 101.0, 100.5, 100.8, 102.0]
        chart = {"chart": {"result": [{"meta": {"symbol": "M&M.NS"}, "timestamp": ts, "indicators": {"quote": [{
            "close": closes, "high": [c + 0.2 for c in closes], "low": [c - 0.2 for c in closes],
            "volume": [1000] * 5}]}}]}}
        with open("M&M.NS.json", "w") as fh:
            json.dump(chart, fh)
        code, out, err = run(["orb", "--offline", "M&M.NS.json", "--now", "2026-12-01 09:40"])
        self.assertEqual(code, 0, err)
        with open("trader/watchlist.json") as fh:
            doc = json.load(fh)
        self.assertEqual(doc["hits"][0]["symbol"], "M&M.NS")
        self.assertEqual(doc["hits"][0]["at"], "9:40 AM")
        self.assertIn("(9:15 to 9:30 AM)", out)

    def test_default_market_is_us(self):
        self.config({})
        self.assertEqual(scan.market_of(None, "trader/config.json"), "US")
        self.assertEqual(scan.market_of("IN", "trader/config.json"), "IN")
        self.config({"market": "uk"})
        with self.assertRaises(scan.ScanError):
            scan.market_of(None, "trader/config.json")


if __name__ == "__main__":
    unittest.main()
