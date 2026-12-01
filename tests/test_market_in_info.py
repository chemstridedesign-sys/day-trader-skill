"""IN market: alerts, news, analyst figures and the Pelosi tracker, all offline with made-up data."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load

alerts = load("trader-alerts", "alerts")
news = load("trader-news", "news")
facts = load("trader-analyst", "facts")
ptr = load("trader-pelosi", "ptr")

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><item>
<title>Mahindra &amp; Mahindra sales rise in November - Example Paper</title>
<link>https://example.com/mm</link><guid>g1</guid>
<pubDate>Tue, 01 Dec 2026 04:30:00 GMT</pubDate></item><item>
<title>Bad link item - Example Paper</title><link>javascript:alert(1)</link><guid>g2</guid>
<pubDate>Tue, 01 Dec 2026 04:00:00 GMT</pubDate></item></channel></rss>"""
ANN = [{"seq_id": "1", "desc": "Outcome of Board Meeting", "attchmntText": "Financial results for the quarter",
        "attchmntFile": "https://nsearchives.nseindia.in/corporate/example.pdf", "an_dt": "01-Dec-2026 11:16:58",
        "sm_name": "Mahindra & Mahindra Limited"}]


def series(kind, points):
    return {"meta": {"type": [kind]}, kind: [{"asOfDate": d, "reportedValue": {"raw": v}} for d, v in points]}


FUNDAMENTALS = {"timeseries": {"result": [
    series("quarterlyTotalRevenue", [("2025-09-30", 1000e7), ("2026-06-30", 1100e7), ("2026-09-30", 1200e7)]),
    series("quarterlyNetIncome", [("2025-09-30", 100e7), ("2026-09-30", 150e7)]),
    series("quarterlyDilutedEPS", [("2025-09-30", 10.0), ("2026-09-30", 15.0)]),
]}}


class In(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        os.mkdir("offline")
        self.write("trader/config.json", {"market": "IN"})
        with open("trader/universe.txt", "w") as fh:
            fh.write("M&M.NS|Mahindra & Mahindra Limited\n")

    def tearDown(self):
        for mod in (alerts, news, facts):
            mod.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def write(self, path, doc):
        with open(path, "w") as fh:
            if isinstance(doc, str):
                fh.write(doc)
            else:
                json.dump(doc, fh)

    def run_(self, mod, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    # alerts

    def test_nse_clock(self):
        code, out, _ = self.run_(alerts, ["clock", "--now", "2026-12-01 10:00"])
        self.assertEqual(code, 0)
        self.assertIn("NSE OPEN", out)
        self.assertIn("09:15 to 15:30", out)
        code, out, _ = self.run_(alerts, ["clock", "--now", "2026-12-25 10:00"])
        self.assertEqual(code, 1)
        self.assertIn("NSE holiday: Christmas", out)
        self.assertIn("Next open: 2026-12-28 09:15 IST", out)

    def test_plan_alerts_flat_by_and_quotes(self):
        self.write("trader/plan.json", {"symbol": "M&M.NS", "date": "2026-12-01", "stop": 3480.0, "target": 3540.0})
        code, _, err = self.run_(alerts, ["add", "--from-plan"])
        self.assertEqual(code, 0, err)
        self.write("offline/yahoo-M&M.NS.json", {"chart": {"result": [{"meta": {
            "regularMarketPrice": 3479.5, "previousClose": 3500.0, "regularMarketTime": 1796117400},
            "indicators": {"quote": [{}]}}]}})
        code, out, err = self.run_(alerts, ["check", "--offline", "offline", "--now", "2026-12-01 15:10"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("at or below your stop Rs 3480", out)
        self.assertIn("it is 15:10 IST (set for 15:10)", out)
        self.assertIn("cancel the other", out)
        self.assertNotIn("$", out)

    def test_quote_url_and_no_stooq(self):
        alerts.use_market("IN")
        self.assertIn("/chart/M%26M.NS?", alerts.yahoo_url("M&M.NS"))
        code, _, err = self.run_(alerts, ["quote", "TCS", "--source", "stooq"])
        self.assertEqual(code, 1)
        self.assertIn("no stooq source for NSE", err)

    # news

    def test_news_from_google_and_nse(self):
        self.write("offline/google-M&M.xml", RSS)
        self.write("offline/nse-M&M.json", ANN)
        code, out, err = self.run_(news, ["--tickers", "M&M", "--offline", "offline", "--now",
                                          "2026-12-01T06:00:00Z", "--no-moves", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        by_source = {i["source"]: i for i in doc["items"] if i["link"]}
        self.assertEqual(sorted(by_source), ["Google News", "NSE"])
        filing = by_source["NSE"]
        self.assertTrue(filing["important"])
        self.assertEqual(filing["time"], "2026-12-01T05:46:58+00:00")       # 11:16:58 IST
        self.assertEqual(filing["touches"], ["M&M.NS"])
        self.assertEqual([i["link"] for i in doc["items"] if "Bad link" in i["title"]], [""])
        self.assertNotIn("SEC", " ".join(doc["notes"]))

    def test_a_block_page_is_a_note_not_a_crash(self):
        self.write("offline/google-M&M.xml", RSS)
        self.write("offline/nse-M&M.json", "<html>Access Denied</html>")
        code, out, _ = self.run_(news, ["--tickers", "M&M", "--offline", "offline", "--now",
                                        "2026-12-01T06:00:00Z", "--no-moves"])
        self.assertEqual(code, 0)
        self.assertIn("note: NSE announcements for M&M.NS: NSE did not send announcements", out)
        self.assertIn("IST", out)

    # analyst

    def test_figures_are_marked_unofficial_and_gaps_stay_blank(self):
        self.write("offline/yahoo-TCS.json", FUNDAMENTALS)
        self.write("offline/nse-TCS.json", ANN)
        code, out, err = self.run_(facts, ["TCS", "--offline", "offline", "--metrics", "trader/metrics.json"])
        self.assertEqual(code, 0, err)
        self.assertIn("Rs crore; Yahoo Finance, unofficial", out)
        self.assertIn("1,200", out)
        self.assertIn("20.0%", out)# revenue on a year earlier
        self.assertIn("example.pdf", out)
        with open("trader/metrics.json") as fh:
            row = json.load(fh)["companies"][0]
        self.assertEqual((row["ticker"], row["revenue_growth_yoy"], row["eps_growth_yoy"], row["currency"]),
                         ("TCS.NS", 20.0, 50.0, "INR"))
        rows = facts.yahoo_quarters(FUNDAMENTALS)
        self.assertEqual([r["end"] for r in rows], ["2026-09-30", "2026-06-30", "2025-09-30"])
        self.assertIsNone(rows[1]["revenue_yoy"])                  # no quarter a year earlier
        self.assertIsNone(rows[0]["gross_margin"])

    # pelosi

    def test_pelosi_is_not_available(self):
        for argv in (["index", "--member", "pelosi"], ["new"], ["fetch", "1"], ["parse", "nofile.txt"]):
            code, out, err = self.run_(ptr, argv)
            self.assertEqual((code, err), (0, ""), argv)
            self.assertIn("not available for IN", out)
        code, out, _ = self.run_(ptr, ["index", "--json"])
        self.assertIs(json.loads(out)["available"], False)


if __name__ == "__main__":
    unittest.main()
