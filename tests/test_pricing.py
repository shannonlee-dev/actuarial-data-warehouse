import csv
import re
import unittest
from pathlib import Path

from generator import params
from generator.lifetable import qx
from generator.pricing import (
    pricing_qx, net_annual_premium, loading, main_premium, rider_premium,
)

ROOT = Path(__file__).resolve().parent.parent


class PricingTest(unittest.TestCase):
    def test_qx_lookup(self):
        with open(ROOT / "data/reference/life_tables/lt2025_qx.csv", encoding="utf-8") as f:
            rows = {r["age"]: r for r in csv.DictReader(f)}
        self.assertEqual(qx(2025, "M", 40), float(rows["40"]["qx_male"]))
        self.assertEqual(qx(2017, "M", 40), qx(2020, "M", 40))
        self.assertEqual(qx(2025, "F", 105), 1.0)

    def test_pricing_qx_hits_anchors(self):
        for (sex, age), want in params.PRICING_ANCHORS_QX.items():
            self.assertAlmostEqual(pricing_qx(sex, age) / want, 1.0, delta=1e-9)

    def test_premium_anchor_within_10pct(self):
        for (sex, age), want in params.PREMIUM_ANCHORS.items():
            got = main_premium(sex, age, 60 - age, 60 - age, 100_000_000, "standard")
            self.assertLessEqual(abs(got / want - 1), 0.10, (sex, age, got, want))

    def test_preferred_and_rounding(self):
        for sex in ("M", "F"):
            for age, term, pay, si in [(30, 30, 20, 100_000_000), (45, 15, 15, 200_000_000)]:
                std = main_premium(sex, age, term, pay, si, "standard")
                pre = main_premium(sex, age, term, pay, si, "preferred")
                self.assertEqual(std % 10, 0)
                self.assertEqual(pre % 10, 0)
                unrounded = net_annual_premium(sex, age, term, pay, si) / 12 * loading(sex)
                d = params.PREFERRED_DISCOUNT[sex]
                self.assertEqual(pre, int(round(unrounded * (1 - d), -1)))
                self.assertEqual(std, int(round(unrounded, -1)))

    def test_net_premium_hand_computed(self):
        v = 1 / (1 + params.INTEREST)
        si = 100_000_000
        for sex, x in (("M", 40), ("F", 35)):
            q0, q1, q2 = (pricing_qx(sex, x + t) for t in range(3))
            p0, p1 = 1 - q0, 1 - q1
            # 1년 만기, 1년 납: SI*v*q
            self.assertAlmostEqual(net_annual_premium(sex, x, 1, 1, si) / (si * v * q0), 1.0, delta=1e-12)
            # 2년 만기, 1년 납: 분모 ä = 1
            want = si * (v * q0 + v ** 2 * p0 * q1)
            self.assertAlmostEqual(net_annual_premium(sex, x, 2, 1, si) / want, 1.0, delta=1e-12)
            # 3년 만기, 2년 납: 분모 ä = 1 + v*p0
            a1 = v * q0 + v ** 2 * p0 * q1 + v ** 3 * p0 * p1 * q2
            want = si * a1 / (1 + v * p0)
            self.assertAlmostEqual(net_annual_premium(sex, x, 3, 2, si) / want, 1.0, delta=1e-12)

    def test_rider_premium(self):
        self.assertEqual(rider_premium(100_000_000), 2_000)
        self.assertEqual(rider_premium(50_000_000), 1_000)

    def test_params_have_source_labels(self):
        lines = (ROOT / "generator/params.py").read_text(encoding="utf-8").splitlines()
        pat = re.compile(r"^[A-Z][A-Z0-9_, ]*\s*=")
        found = 0
        for i, line in enumerate(lines):
            if pat.match(line):
                found += 1
                ctx = line + (lines[i - 1] if i else "")
                self.assertTrue(any(w in ctx for w in ("관측", "계산", "가정")), line)
        self.assertGreater(found, 30)


if __name__ == "__main__":
    unittest.main()
