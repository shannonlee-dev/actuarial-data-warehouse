import random
import unittest
from dataclasses import replace
from datetime import date

from generator import params
from generator.policies import Policy, sample_policy, completed_age


def _rng(seed="p"):
    return random.Random(seed)


class TestPolicies(unittest.TestCase):
    def test_deterministic(self):
        a = sample_policy(_rng("s"), "X", date(2022, 5, 17))
        b = sample_policy(_rng("s"), "X", date(2022, 5, 17))
        self.assertEqual(a, b)
        self.assertEqual(replace(a, policy_id="Y").policy_id, "Y")

    def test_constraints_hold_for_5000(self):
        rng = _rng("c")
        for i in range(5000):
            issue = date(2014, 7, 1).fromordinal(date(2014, 7, 1).toordinal() + rng.randrange(4000))
            p = sample_policy(rng, f"{i:012d}", issue)
            self.assertTrue(19 <= p.entry_age <= 65)
            self.assertGreaterEqual(p.term_months, 120)
            self.assertLessEqual(p.pay_months, p.term_months)
            self.assertEqual(completed_age(p.birth_date, p.issue_date), p.entry_age)
            self.assertLessEqual(p.rider_sum_insured_krw,
                                 min(p.sum_insured_krw, params.RIDER_SI_CAP))
            self.assertEqual(p.main_premium_krw % 10, 0)
            self.assertGreater(p.main_premium_krw, 0)
            self.assertEqual(p.rider_premium_krw % 10, 0)
            self.assertEqual(p.rider_premium_krw > 0, p.rider_sum_insured_krw > 0)
            self.assertEqual(p.monthly_premium_krw, p.main_premium_krw + p.rider_premium_krw)
            self.assertEqual(p.last_due_month, p.pay_months)
            self.assertEqual(p.group_id, f"TERM01-{issue.year}")
            self.assertEqual(p.term_months % 12, 0)

    def test_mix_close_to_params(self):
        rng = _rng("m")
        ps = [sample_policy(rng, str(i), date(2022, 3, 15)) for i in range(5000)]
        n = len(ps)
        tol = 0.03
        self.assertAlmostEqual(sum(p.sex == "M" for p in ps) / n, params.SEX_MIX["M"], delta=tol)
        for k, w in params.CHANNEL_MIX.items():
            self.assertAlmostEqual(sum(p.channel == k for p in ps) / n, w, delta=tol, msg=k)
        for k, w in params.SUM_INSURED_MIX.items():
            self.assertAlmostEqual(sum(p.sum_insured_krw == k for p in ps) / n, w, delta=tol, msg=k)
        self.assertAlmostEqual(sum(p.rider_sum_insured_krw > 0 for p in ps) / n,
                               params.RIDER_RATE, delta=tol)
        self.assertAlmostEqual(sum(p.entry_age for p in ps) / n, 42, delta=1.5)

    def test_pricing_basis_boundaries(self):
        for d, basis in [(date(2019, 3, 31), "KIDI8"), (date(2019, 4, 1), "KIDI9"),
                         (date(2024, 3, 31), "KIDI9"), (date(2024, 4, 1), "KIDI10")]:
            self.assertEqual(sample_policy(_rng(), "X", d).pricing_basis, basis)

    def test_birth_date_leap_cases(self):
        self.assertEqual(completed_age(date(2000, 2, 29), date(2023, 2, 28)), 22)
        self.assertEqual(completed_age(date(2000, 2, 29), date(2023, 3, 1)), 23)
        self.assertEqual(completed_age(date(2000, 2, 29), date(2024, 2, 29)), 24)
        rng = _rng("leap")
        for issue in (date(2024, 2, 29), date(2023, 3, 1), date(2023, 2, 28), date(2020, 2, 29)):
            for _ in range(300):
                p = sample_policy(rng, "X", issue)
                self.assertEqual(completed_age(p.birth_date, issue), p.entry_age)

    def test_birth_date_covers_full_range(self):
        # 모든 가능한 생일이 닿는지: 같은 가입일·나이에서 최소~최대 폭이 약 1년
        rng = _rng("range")
        issue = date(2023, 6, 15)
        by_age = {}
        for _ in range(8000):
            p = sample_policy(rng, "X", issue)
            by_age.setdefault(p.entry_age, []).append(p.birth_date)
        ds = by_age[42]
        self.assertGreater((max(ds) - min(ds)).days, 355)
        self.assertLessEqual((max(ds) - min(ds)).days, 364)

    def test_term_and_pay_rules(self):
        rng = _rng("t")
        for i in range(3000):
            p = sample_policy(rng, str(i), date(2022, 1, 10))
            self.assertIn(p.pay_months, (120, 240, p.term_months))
            if p.term_months == 120:
                self.assertEqual(p.pay_months, 120)
