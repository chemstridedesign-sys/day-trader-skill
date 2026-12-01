"""IN market: rupee sizing and the risk check, charges included."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

size = load("trader-budget", "size")
check = load("trader-risk", "check")
nse = load("trader-alerts", "nse")
EXAMPLE = os.path.join(ROOT, "trader-budget", "config.in.example.json")
NOW = "2026-12-01 10:15"
PLAN = {"symbol": "RELIANCE.NS", "side": "buy", "date": "2026-12-01", "setup": "orb", "entry": 1388.0,
        "entry_time": "10:15 AM", "stop": 1378.0, "target": 1408.0, "flat_by": "15:10", "market": "IN"}


def example(**over):
    with open(EXAMPLE) as fh:
        c = json.load(fh)
    c.update(over)
    return c


class InMoney(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        os.mkdir("trader")
        self.config(example())
        self.plan(PLAN)

    def tearDown(self):
        size.use_market("US")
        check.use_market("US")
        os.chdir(self.old)
        self.tmp.cleanup()

    def config(self, doc):
        with open("trader/config.json", "w") as fh:
            json.dump(doc, fh)

    def plan(self, doc):
        with open("trader/plan.json", "w") as fh:
            json.dump(doc, fh)

    def run_(self, mod, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mod.main(argv)
        return code, out.getvalue(), err.getvalue()

    def sized(self):
        code, out, err = self.run_(size, ["--now", NOW, "--write"])
        self.assertEqual(code, 0, out + err)
        with open("trader/orders.json") as fh:
            return json.load(fh), out

    def checked(self, now=NOW, **kw):
        code, out, err = self.run_(check, ["--now", now, "--json"])
        self.assertTrue(out, err)
        return code, json.loads(out)

    def test_example_config_matches_the_module_defaults(self):
        c = example()
        self.assertIs(c["paper"], True)
        self.assertEqual(c["costs"], nse.COSTS)
        for k, v in nse.DEFAULTS.items():
            if k in c and k != "budget":
                self.assertEqual(c[k], v, k)

    def test_charges_count_inside_the_max_loss(self):
        doc, out = self.sized()
        o = doc["orders"][0]
        qty = int(o["qty"])
        self.assertEqual((o["symbol"], o["stop_loss_stop_price"], o["take_profit_limit_price"]),
                         ("RELIANCE.NS", "1378.00", "1408.00"))
        # Rs 500 / Rs 10 a share would be 50 shares without charges
        self.assertLess(qty, 50)
        self.assertLessEqual(nse.loss_at_stop(1388, 1378, qty), 500)
        self.assertGreater(nse.loss_at_stop(1388, 1378, qty + 1), 500)
        self.assertEqual(o["plan"]["max_loss"], nse.loss_at_stop(1388, 1378, qty))
        self.assertEqual(o["plan"]["charges"], nse.costs(1388, 1378, qty)["total"])
        self.assertTrue(doc["paper"])
        self.assertIn("Rs ", out)
        self.assertNotIn("$", out)

    def test_reward_risk_is_measured_after_charges(self):
        self.plan(dict(PLAN, target=1398.0))          # 1R before charges
        code, out, err = self.run_(size, ["--now", NOW])
        self.assertEqual(code, 1)
        self.assertIn("after charges", out)

    def test_the_sized_order_passes_and_one_more_share_does_not(self):
        doc, _ = self.sized()
        code, res = self.checked()
        self.assertEqual(code, 0, res)
        r = res["results"][0]
        self.assertEqual((res["market"], r["verdict"]), ("IN", "PASS"))
        self.assertEqual(r["max_loss"], doc["orders"][0]["plan"]["max_loss"])
        self.assertLess(r["reward_risk"], 2.0)

        doc["orders"][0]["qty"] = str(int(doc["orders"][0]["qty"]) + 1)
        with open("trader/orders.json", "w") as fh:
            json.dump(doc, fh)
        code, res = self.checked()
        self.assertEqual(code, 1)
        self.assertIn("plus charges", " ".join(res["results"][0]["reasons"]))

    def reasons(self, edit=None, now=NOW):
        doc, _ = self.sized()
        if edit:
            doc["orders"][0].update(edit)
            with open("trader/orders.json", "w") as fh:
                json.dump(doc, fh)
        code, res = self.checked(now)
        return " | ".join(res["results"][0]["reasons"])

    def test_blocks(self):
        self.assertIn("not on the Rs 0.10 tick", self.reasons({"stop_loss_stop_price": "1378.05"}))
        self.assertIn("does not look like an NSE symbol", self.reasons({"symbol": "RELIANCE"}))
        self.assertIn("day order", self.reasons({"time_in_force": "gtc"}))
        self.assertIn("no new entries after 14:45 IST", self.reasons(now="2026-12-01 14:50"))
        self.assertIn("no new entries before 09:30 IST", self.reasons(now="2026-12-01 09:20"))
        self.assertIn("NSE holiday: Christmas", self.reasons(now="2026-12-25 10:15"))

    def test_an_unconfirmed_holiday_year_blocks_entries(self):
        doc, _ = self.sized()
        code, res = self.checked("2027-01-05 10:15")
        self.assertEqual(code, 1)
        self.assertIn("holiday list for 2027 is not confirmed", " ".join(res["results"][0]["reasons"]))

    def test_daily_loss_counts_charges(self):
        self.config(example(max_daily_loss_inr=900))
        doc, _ = self.sized()
        os.makedirs("trader/state", exist_ok=True)
        with open("trader/state/broker.json", "w") as fh:
            json.dump({"orders": [{"status": "placed", "date": "2026-12-01", "symbol": "TCS.NS", "side": "buy",
                                   "kind": "entry", "max_loss": 480.0}]}, fh)
        code, res = self.checked()
        self.assertEqual(code, 1)
        self.assertIn("daily loss", " ".join(res["results"][0]["reasons"]))

    def test_us_check_refuses_an_nse_order(self):
        self.sized()
        self.config({"budget": 100000})
        code, res = self.checked()
        self.assertIn("sized for NSE", " ".join(res["results"][0]["reasons"]))

    def test_usd_limits_are_ignored_for_in(self):
        self.config(example(max_loss_per_trade_usd=999999))
        doc, _ = self.sized()
        self.assertLessEqual(doc["orders"][0]["plan"]["max_loss"], 500)


if __name__ == "__main__":
    unittest.main()
