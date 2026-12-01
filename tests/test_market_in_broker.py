"""IN market: Kite tickets (never sent) and the user's yes on NSE names."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

size = load("trader-budget", "size")
check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")
EXAMPLE = os.path.join(ROOT, "trader-budget", "config.in.example.json")
NOW = "2026-12-01 10:15"


def order(symbol="RELIANCE.NS", qty="28"):
    return {"symbol": symbol, "side": "buy", "qty": qty, "type": "market", "time_in_force": "day",
            "order_class": "bracket", "take_profit_limit_price": "1408.00", "stop_loss_stop_price": "1378.00",
            "plan": {"market": "IN", "entry": 1388.0, "stop": 1378.0, "target": 1408.0, "max_loss": 310.0}}


class InBroker(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        with open(EXAMPLE) as fh:
            self.cfg = json.load(fh)
        self.config()
        with open("trader/plan.json", "w") as fh:
            json.dump({"symbol": "RELIANCE.NS", "side": "buy", "date": "2026-12-01", "setup": "orb", "entry": 1388.0,
                       "stop": 1378.0, "target": 1408.0, "flat_by": "15:10"}, fh)

    def tearDown(self):
        for mod in (size, check, ticket):
            mod.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def config(self, **over):
        self.cfg.update(over)
        with open("trader/config.json", "w") as fh:
            json.dump(self.cfg, fh)

    def run_(self, mod, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def prepare(self):
        self.assertEqual(self.run_(size, ["--now", NOW, "--write"])[0], 0)
        self.assertEqual(self.run_(check, ["--now", NOW])[0], 0)

    def test_no_parameters_before_the_risk_check(self):
        self.run_(size, ["--now", NOW, "--write"])
        code, out, _ = self.run_(ticket, ["show", "--now", NOW])
        self.assertEqual(code, 1)
        self.assertIn("NOT READY", out)
        self.assertNotIn("tradingsymbol", out)

    def test_ticket_prints_kite_parameters_and_sends_nothing(self):
        self.prepare()
        code, out, err = self.run_(ticket, ["show", "--index", "1", "--now", NOW, "--json"])
        self.assertEqual(code, 0, err)
        t = json.loads(out)
        self.assertEqual((t["sends"], t["paper"], t["broker"]), (False, True, "kite"))
        entry, stop, target = [o["params"] for o in t["kite_orders"]]
        self.assertEqual((entry["tradingsymbol"], entry["exchange"], entry["product"], entry["transaction_type"],
                          entry["order_type"], entry["market_protection"]),
                         ("RELIANCE", "NSE", "MIS", "BUY", "MARKET", -1))
        self.assertEqual((stop["order_type"], stop["transaction_type"], stop["trigger_price"]), ("SL-M", "SELL", 1378.0))
        self.assertEqual((target["order_type"], target["price"]), ("LIMIT", 1408.0))
        self.assertNotIn("market_protection", target)

        code, out, _ = self.run_(ticket, ["show", "--now", NOW])
        self.assertIn("PAPER (simulated)", out)
        self.assertIn("NOTHING IS SENT", out)
        self.assertIn("cancel the other", out)
        self.assertNotIn("place_stock_order", out)

    def test_the_module_has_no_way_to_send(self):
        with open(os.path.join(ROOT, "trader-broker", "ticket.py"), encoding="utf-8") as fh:
            src = fh.read()
        for word in ("urllib", "http.client", "socket", "subprocess", "kiteconnect", "requests"):
            self.assertNotIn("import %s" % word, src)
        self.assertNotIn("api.kite.trade", src)

    def test_paper_flow_to_a_simulated_fill(self):
        self.prepare()
        code, out, _ = self.run_(ticket, ["approve", "--index", "1", "--reply", "yes", "--now", NOW])
        self.assertEqual(code, 0, out)
        self.assertIn("nothing goes to a broker", out)
        with open("trader/orders.json") as fh:
            qty = json.load(fh)["orders"][0]["qty"]
        code, out, err = self.run_(ticket, ["result", "--index", "1", "--status", "placed", "--filled-qty", qty,
                                            "--filled-price", "1388.10", "--now", NOW])
        self.assertEqual(code, 0, err)
        with open("trader/portfolio.json") as fh:
            self.assertEqual(json.load(fh)["positions"][0]["ticker"], "RELIANCE.NS")
        with open("trader/state/broker.json") as fh:
            placed = [r for r in json.load(fh)["orders"] if r["status"] == "placed"][0]
        self.assertGreater(placed["max_loss"], int(qty) * 10)      # charges are in the logged loss
        self.assertTrue(placed["at"].endswith("+05:30"))

        code, out, err = self.run_(ticket, ["flatten", "--symbol", "RELIANCE", "--now", "2026-12-01 15:05"])
        self.assertEqual(code, 0, err)
        self.assertIn("Cancel the open stop-loss and target", out)
        code, res, _ = self.run_(check, ["--now", "2026-12-01 15:05"])
        self.assertEqual(code, 0, res)
        code, out, _ = self.run_(ticket, ["show", "--now", "2026-12-01 15:05"])
        self.assertIn('"transaction_type": "SELL"', out)

    def test_a_us_risk_check_does_not_make_a_ticket_ready(self):
        self.prepare()
        with open("trader/state/risk.json") as fh:
            risk = json.load(fh)
        del risk["market"]
        with open("trader/state/risk.json", "w") as fh:
            json.dump(risk, fh)
        code, out, _ = self.run_(ticket, ["show", "--now", NOW])
        self.assertIn("not run for NSE", out)

    def yes(self, reply, sym="RELIANCE.NS", batch=("RELIANCE.NS",)):
        ticket.use_market("IN")
        ticket.load_cfg("trader/config.json")
        return ticket.parse_yes(reply, order(sym), list(batch))[0]

    def test_yes_on_nse_names(self):
        for reply in ("yes", "yes RELIANCE", "Yes, reliance.ns 28", "yes NSE:RELIANCE"):
            self.assertTrue(self.yes(reply), reply)
        # digits, & and hyphens inside the order's own name are not amounts
        self.assertTrue(self.yes("yes 360ONE", "360ONE.NS", ["360ONE.NS"]))
        self.assertTrue(self.yes("yes M&M 28", "M&M.NS", ["M&M.NS"]))
        self.assertTrue(self.yes("yes bajaj-auto", "BAJAJ-AUTO.NS", ["BAJAJ-AUTO.NS"]))

    def test_yes_that_names_another_stock_is_refused(self):
        batch = ["RELIANCE.NS", "HDFCBANK.NS", "BAJAJ-AUTO.NS", "BAJAJFINSV.NS"]
        for reply in ("yes HDFCBANK", "yes bajaj-auto", "yes BAJAJFINSV", "yes TCS.NS"):
            self.assertFalse(self.yes(reply, batch=batch), reply)
        with open("trader/watchlist.json", "w") as fh:
            json.dump({"hits": [{"symbol": "ADANIPORTS.NS"}]}, fh)
        self.assertFalse(self.yes("yes ADANIPORTS"))
        # a name that is in no batch, watchlist or holding, and a name in another script
        for reply in ("yes SBIN", "yes infosys", "yes \u091f\u0940\u0938\u0940\u090f\u0938"):
            self.assertFalse(self.yes(reply), reply)
        for reply in ("sure", "ok", "yes to all", "yes 29", "yes but wait", "yes?"):
            self.assertFalse(self.yes(reply), reply)


if __name__ == "__main__":
    unittest.main()
