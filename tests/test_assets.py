import unittest
from collections import defaultdict
from datetime import date
from fractions import Fraction

from generator import params
from generator.assets import build_assets

D1, D2 = "2025-03-31", "2025-06-30"
DOMESTIC = ("ktb", "special_muni_bond", "corporate_bond")
BONDS = DOMESTIC + ("foreign_bond",)
RATE_SENSITIVE = BONDS + ("policy_loan", "mortgage_pf_loan", "corporate_loan")
ASSET_COLS = ["asset_id", "as_of_date_val", "asset_type", "currency", "rating", "hedged",
              "maturity_date", "duration", "book_value_krw", "fair_value_krw"]


class AssetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = build_assets(1)

    def at(self, d, types=None):
        return [a for a in self.data.assets
                if a["as_of_date_val"] == d and (types is None or a["asset_type"] in types)]

    def shares(self, rows, key):
        total = sum(a["book_value_krw"] for a in rows)
        out = defaultdict(int)
        for a in rows:
            out[a[key]] += a["book_value_krw"]
        return {k: v / total for k, v in out.items()}

    def capital(self, d):
        return [c for c in self.data.capital_accounts if c["as_of_date_val"] == d]

    def test_columns(self):
        self.assertEqual(list(self.data.assets[0]), ASSET_COLS)
        self.assertEqual(list(self.data.balance_sheet[0]),
                         ["as_of_date_val", "line_id", "line_name", "side", "amount_krw"])
        self.assertEqual(list(self.data.capital_accounts[0]),
                         ["as_of_date_val", "account_id", "account_name", "amount_krw",
                          "capital_class", "deduction"])

    def test_counts_and_weights(self):
        for d in (D1, D2):
            rows = self.at(d)
            self.assertEqual(len(rows), 500)
            self.assertEqual(len({a["asset_id"] for a in rows}), 500)
            self.assertEqual({a["asset_type"] for a in rows}, set(params.ASSET_MIX))
            for t, (pct, count) in params.ASSET_MIX.items():
                of_type = self.at(d, (t,))
                self.assertEqual(len(of_type), count, t)
                self.assertEqual(sum(a["book_value_krw"] for a in of_type),
                                 params.INVESTED_ASSETS * pct // 100, t)
            for a in rows:
                for k in ("book_value_krw", "fair_value_krw"):
                    self.assertIs(type(a[k]), int)
                    self.assertGreater(a[k], 0)

    def test_same_assets_both_dates(self):
        strip = lambda rows: [{k: v for k, v in a.items()
                               if k not in ("as_of_date_val", "fair_value_krw")} for a in rows]
        self.assertEqual(strip(self.at(D1)), strip(self.at(D2)))

    def test_fair_values(self):
        for a, b in zip(self.at(D1), self.at(D2)):
            self.assertEqual(a["fair_value_krw"], a["book_value_krw"])
            if a["asset_type"] in RATE_SENSITIVE:
                expected = round(a["fair_value_krw"] * (1 - Fraction(str(a["duration"]))
                                 * Fraction(str(params.RATE_CHANGE_Q2))))
                self.assertEqual(b["fair_value_krw"], expected)
                self.assertGreater(b["fair_value_krw"], a["fair_value_krw"])
            else:
                self.assertEqual(b["fair_value_krw"], a["fair_value_krw"])

    def test_maturity_and_duration(self):
        for a in self.at(D1):
            if a["asset_type"] in RATE_SENSITIVE:
                term = (date.fromisoformat(a["maturity_date"]) - date(2025, 6, 30)).days / 365
                self.assertGreater(term, 0)
                self.assertGreater(a["duration"], 0)
                self.assertLessEqual(a["duration"], term)
            else:
                self.assertEqual((a["maturity_date"], a["duration"]), ("", ""))

    def test_domestic_bond_duration(self):
        rows = self.at(D1, DOMESTIC)
        weighted = (sum(a["duration"] * a["book_value_krw"] for a in rows)
                    / sum(a["book_value_krw"] for a in rows))
        self.assertTrue(10 <= weighted <= 15, weighted)

    def test_ratings_and_currency(self):
        got = self.shares(self.at(D1, DOMESTIC), "rating")
        self.assertLessEqual(set(got), set(params.RATING_MIX_DOMESTIC))
        for rating, target in params.RATING_MIX_DOMESTIC.items():
            self.assertAlmostEqual(got.get(rating, 0), target, delta=0.05, msg=rating)
        self.assertEqual({a["rating"] for a in self.at(D1, ("ktb",))}, {"risk_free"})
        self.assertNotIn("risk_free", {a["rating"] for a in self.at(D1, ("corporate_bond",))})
        foreign = self.at(D1, ("foreign_bond",))
        for key, mix in (("rating", params.RATING_MIX_FOREIGN), ("currency", params.CURRENCY_MIX)):
            got = self.shares(foreign, key)
            self.assertLessEqual(set(got), set(mix))
            for k, target in mix.items():
                self.assertAlmostEqual(got.get(k, 0), target, delta=0.05, msg=k)
        self.assertEqual(set(params.CURRENCY_MIX), {"USD", "EUR", "OTHER"})
        self.assertAlmostEqual(self.shares(foreign, "hedged")[1], params.HEDGE_RATIO, delta=0.05)
        for a in self.at(D1):
            if a["asset_type"] != "foreign_bond":
                self.assertEqual((a["currency"], a["hedged"]), ("KRW", 0))
            if a["asset_type"] not in BONDS:
                self.assertEqual(a["rating"], "")

    def test_balance_sheet_balances(self):
        for d in (D1, D2):
            side = defaultdict(int)
            lines = {}
            for r in self.data.balance_sheet:
                if r["as_of_date_val"] == d:
                    self.assertIs(type(r["amount_krw"]), int)
                    side[r["side"]] += r["amount_krw"]
                    lines[r["line_id"]] = r["amount_krw"]
            self.assertEqual(side["asset"], side["liability"] + side["equity"])
            fair = sum(a["fair_value_krw"] for a in self.at(d))
            book = sum(a["book_value_krw"] for a in self.at(d))
            self.assertEqual(lines["invested_assets"], fair)
            self.assertEqual(lines["non_invested_assets"],
                             params.TOTAL_ASSETS - params.INVESTED_ASSETS)
            self.assertEqual(lines["accumulated_oci"], fair - book)
            self.assertEqual(side["liability"], 19_110_000_000_000)

    def test_capital_accounts_follow_equity(self):
        for d in (D1, D2):
            equity = {r["line_id"]: r["amount_krw"] for r in self.data.balance_sheet
                      if r["as_of_date_val"] == d and r["side"] == "equity"}
            basic = {c["account_id"]: c["amount_krw"] for c in self.capital(d)
                     if c["capital_class"] == "basic" and not c["deduction"]}
            self.assertEqual(basic, equity)
            deductions = [c for c in self.capital(d) if c["deduction"]]
            self.assertTrue(deductions)
            self.assertTrue(all(c["amount_krw"] > 0 for c in deductions))

    def test_subordinated_debt_consistent(self):
        amounts = set()
        for d in (D1, D2):
            bs = [r for r in self.data.balance_sheet
                  if r["as_of_date_val"] == d and r["line_id"] == "subordinated_debt"]
            cap = [c for c in self.capital(d) if c["account_id"] == "subordinated_debt"]
            self.assertEqual(bs[0]["side"], "liability")
            self.assertEqual(cap[0]["capital_class"], "supplementary")
            self.assertEqual(bs[0]["amount_krw"], cap[0]["amount_krw"])
            amounts.add(cap[0]["amount_krw"])
        self.assertEqual(len(amounts), 1)

    def test_supplementary_share(self):
        for d in (D1, D2):
            supp = sum(c["amount_krw"] for c in self.capital(d)
                       if c["capital_class"] == "supplementary")
            basic = sum(c["amount_krw"] for c in self.capital(d)
                        if c["capital_class"] == "basic" and not c["deduction"])
            ded = sum(c["amount_krw"] for c in self.capital(d) if c["deduction"])
            share = supp / (basic + supp - ded)
            self.assertTrue(0.38 <= share <= 0.42, share)

    def test_deterministic(self):
        self.assertEqual(build_assets(1), self.data)
        self.assertNotEqual(build_assets(2).assets, self.data.assets)


if __name__ == "__main__":
    unittest.main()
