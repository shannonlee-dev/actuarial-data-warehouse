import csv
import math
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from statistics import NormalDist
from unittest import mock

import compare
from compare import (binomial_interval, build_rows, decision_month, expected_persistency,
                     exposed_months, persists, poisson_interval, write_markdown)
from generator import params
from generator.calendar import due_date, lapse_date
from generator.policies import Policy

ROOT = Path(__file__).resolve().parents[1]
COMMITTED = ROOT / "results" / "comparison.md"


def policy(issue, term_months=240, pay_months=240, channel="GA"):
    return Policy("P", "TERM01", f"TERM01-{issue.year}", issue, date(issue.year - 42, 1, 1), 42,
                  "M", term_months, pay_months, 100_000_000, "standard", channel, "auto_debit",
                  "KIDI9", 0, 15_000, 0)


def contract(p, *events, paid=()):
    """paid = 보험료를 낸 회차. events = (종류, 날짜)."""
    return compare.Contract(p, frozenset(due_date(p.issue_date, k) for k in paid), list(events))


class IntervalTest(unittest.TestCase):
    def test_intervals(self):
        lo, hi = binomial_interval(1000, 0.6)
        self.assertAlmostEqual(lo, 0.5696, delta=0.001)
        self.assertAlmostEqual(hi, 0.6304, delta=0.001)
        self.assertEqual(poisson_interval(2.0), (0, 5))

    def test_small_expected_count_uses_exact_quantiles(self):
        # n·p = 1: P(X=0) = 0.349, P(X<=2) = 0.930, P(X<=3) = 0.987
        self.assertEqual(binomial_interval(10, 0.1), (0.0, 0.3))

    def test_higher_confidence_is_wider(self):
        lo, hi = binomial_interval(1000, 0.6)
        lo2, hi2 = binomial_interval(1000, 0.6, confidence=0.99)
        self.assertTrue(lo2 < lo and hi < hi2)
        # P(X<=5) = 0.98344, P(X<=6) = 0.99547
        self.assertEqual(poisson_interval(2.0, confidence=0.99), (0, 6))


class VerdictTest(unittest.TestCase):
    """판정이 실제로 FAIL을 낼 수 있는지 본다. 신뢰수준은 22행일 때의 값이다."""
    CONFIDENCE = 1 - 0.05 / 22

    def share(self, hits):
        # n=100, p=0.3: 95% 구간 21.0~39.0%, 판정 구간 16.0~44.0%
        return compare._Share("절", "항목", hits, 100, 0.3, "-", "-").judge(self.CONFIDENCE)

    def count(self, count):
        # 기대 2건: 95% 구간 0~5건. P(X<=6) = 0.99547, P(X<=7) = 0.99890이라 판정 구간은 0~7건
        return compare._Count("절", "항목", count, 2.0, "-", "-").judge(self.CONFIDENCE)

    def test_share(self):
        self.assertEqual([(r.verdict, r.outside_95) for r in map(self.share, (30, 42, 45, 15))],
                         [("PASS", False), ("PASS", True), ("FAIL", True), ("FAIL", True)])

    def test_count(self):
        self.assertEqual([(r.verdict, r.outside_95) for r in map(self.count, (2, 6, 7, 8))],
                         [("PASS", False), ("PASS", True), ("PASS", True), ("FAIL", True)])

    def test_mean_age_tolerance(self):
        # 100건이면 표준오차 0.9세, 허용 범위 ±1.8세
        def verdict(age):
            p = replace(policy(date(2022, 1, 1)), entry_age=age)
            return compare._mean_age_row([contract(p)] * 100).verdict
        self.assertEqual([verdict(a) for a in (43.7, 43.9, 40.3, 40.1)],
                         ["PASS", "FAIL", "PASS", "FAIL"])

    def test_premium_tolerance_is_ten_percent(self):
        anchors = params.PREMIUM_ANCHORS
        for ratio, verdict in ((1.09, "PASS"), (1.11, "FAIL"), (0.91, "PASS"), (0.89, "FAIL")):
            with mock.patch.object(compare, "main_premium",
                                   lambda sex, age, *_: round(anchors[sex, age] * ratio)):
                self.assertEqual({r.verdict for r in compare._premium_rows()}, {verdict}, ratio)

    def test_asset_tolerance_is_a_tenth_of_a_point(self):
        def verdicts(moved):    # 국고채에서 moved(만분율)를 현금으로 옮긴다
            weights = {k: pct * 100 for k, (pct, _) in params.ASSET_MIX.items()}
            weights["ktb"] -= moved
            weights["cash"] += moved
            rows = [{"as_of_date_val": d.isoformat(), "asset_type": k, "book_value_krw": str(w)}
                    for d in params.VALUATION_DATES for k, w in weights.items()]
            with mock.patch.object(compare, "_read", lambda path: rows):
                return {r.item: r.verdict for r in compare._asset_rows()}
        self.assertEqual(set(verdicts(8).values()), {"PASS"})
        failed = {item for item, v in verdicts(15).items() if v == "FAIL"}
        self.assertEqual(failed, {"자산 — 국고채", "자산 — 현금"})


def monthly(annual):
    return 1 - (1 - annual) ** (1 / 12)


class ExpectedValueTest(unittest.TestCase):
    """기대값을 params의 숫자와 생명표 값(42·43세 남자)을 직접 적어 따로 계산한다."""

    def test_short_persistency(self):
        # 2021년 판매: 1~2월 해지율 0.3% × 1.15. 사망은 qx 0.00137 × 0.35 × 1년차 0.55
        p = policy(date(2021, 3, 10))
        month = (1 - monthly(0.00137 * 0.35 * 0.55)) * (1 - 0.003 * 1.15)
        self.assertEqual(expected_persistency(p, 1), 1.0)
        self.assertAlmostEqual(expected_persistency(p, 2), month, places=12)
        self.assertAlmostEqual(expected_persistency(p, 3), month ** 2, places=12)

    def test_persistency_through_month_13_uses_control(self):
        # 2022-07-10 판매 GA: 거시 충격 ×1.1, 13회차 봉우리 ×1.2. 13회차는 변화 구간(×1.6) 안이다
        p = policy(date(2022, 7, 10))
        lapses = [0.003] * 2 + [0.020] * 4 + [0.012] * 6 + [0.022 * 1.2]
        deaths = ([0.00146 * 0.35 * 0.55] * 6 + [0.00136 * 0.35 * 0.55] * 6
                  + [0.00150 * 0.35 * 0.6625])
        want = math.prod((1 - monthly(d)) * (1 - w * 1.1) for d, w in zip(deaths, lapses))
        self.assertAlmostEqual(expected_persistency(p, 14), want, places=12)

    def test_expected_deaths(self):
        # 2024-01-10 가입, 석 달 노출 뒤 실효 / 2025-06-21 가입, 첫 달 30일 가운데 10일만 관찰
        first, second = date(2024, 1, 10), date(2025, 6, 21)
        spec = compare._death_spec([
            contract(policy(first), ("lapse", lapse_date(due_date(first, 4))), paid=[1, 2, 3]),
            contract(policy(second), ("death", date(2025, 6, 25)), paid=[1])])
        want = 3 * monthly(0.00143 * 0.35 * 0.55) + monthly(0.00140 * 0.35 * 0.55) * 10 / 30
        self.assertEqual(spec.count, 1)
        self.assertAlmostEqual(spec.mu, want, places=12)

    def test_recorded_share(self):
        # 실효 85%는 실효일(미납 기일의 두 달 뒤 1일)이 6/30까지일 때만, 해약 15%는 날짜 비율만큼
        p = policy(date(2023, 7, 10))
        for k, want in ((13, 1.0), (21, 1.0), (22, 0.15), (23, 0.15), (24, 0.15 * 21 / 30)):
            self.assertAlmostEqual(compare._recorded_share(p, k), want, places=12, msg=k)


class PersistencyTest(unittest.TestCase):
    def test_every_due_date_must_be_paid(self):
        p = policy(date(2021, 1, 31))
        self.assertTrue(persists(contract(p, paid=range(1, 14)), 13))
        self.assertFalse(persists(contract(p, paid=range(1, 13)), 13))
        # 5회차를 못 내 실효했다가 부활한 계약은 유지로 세지 않는다
        self.assertFalse(persists(contract(p, paid=[1, 2, 3, 4, 8, 9, 10, 11, 12, 13]), 13))


class ExposureTest(unittest.TestCase):
    """exposed_months는 (k, 관찰 기간 안 날짜 비율)을 준다."""

    def months(self, c):
        return dict(exposed_months(c))

    def test_new_contract_is_exposed_only_in_paid_months(self):
        issue = date(2024, 1, 10)
        c = contract(policy(issue), ("lapse", lapse_date(due_date(issue, 4))), paid=[1, 2, 3])
        self.assertEqual(self.months(c), {1: 1.0, 2: 1.0, 3: 1.0})

    def test_last_month_is_cut_at_window_end(self):
        c = contract(policy(date(2025, 6, 21)), paid=[1])
        self.assertEqual(self.months(c), {1: 10 / 30})      # 6/21~6/30, 한 달은 30일

    def test_first_month_is_cut_at_window_start(self):
        issue = date(2020, 6, 21)
        c = contract(policy(issue), ("surrender", date(2020, 8, 3)), paid=[2])
        self.assertEqual(self.months(c), {1: 20 / 30, 2: 1.0})      # 7/1~7/20

    def test_grace_at_window_start_is_not_exposed(self):
        issue = date(2020, 5, 21)       # 6/21 보험료를 못 내 8/1에 실효
        c = contract(policy(issue), ("lapse", date(2020, 8, 1)))
        self.assertEqual(self.months(c), {})

    def test_paid_up_contract_stays_exposed_until_exit(self):
        issue = date(2014, 8, 5)        # 120회차 기일 2024-07-05, 납입완료 다음 날
        c = contract(policy(issue, 240, 120), ("paid_up", date(2024, 7, 6)),
                     ("surrender", date(2024, 9, 20)), paid=range(72, 121))
        months = self.months(c)
        self.assertEqual(max(months), 122)      # 9/5 시작 월
        self.assertEqual([months[k] for k in (120, 121, 122)], [1.0] * 3)


class DecisionMonthTest(unittest.TestCase):
    def test_lapse_goes_back_to_last_paid_month(self):
        for issue in (date(2022, 1, 31), date(2022, 2, 28), date(2022, 11, 1)):
            p = policy(issue)
            for k in (12, 13, 24):
                on = lapse_date(due_date(issue, k + 1))
                self.assertEqual(decision_month(p, "lapse", on), k, issue)

    def test_surrender_is_in_the_month_of_its_date(self):
        p = policy(date(2022, 1, 31))
        self.assertEqual(decision_month(p, "surrender", date(2023, 1, 30)), 12)
        self.assertEqual(decision_month(p, "surrender", date(2023, 1, 31)), 13)
        self.assertEqual(decision_month(p, "surrender", date(2023, 2, 28)), 14)


class ComparisonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = build_rows()

    def test_all_rows_have_basis(self):
        self.assertTrue(self.rows)
        for row in self.rows:
            self.assertTrue(row.basis_note.strip(), row.item)
            self.assertIn(row.verdict, ("PASS", "FAIL", "비교불가"), row.item)
            if row.verdict == "비교불가":
                self.assertIn("사유:", row.basis_note, row.item)
        self.assertEqual(len({r.item for r in self.rows}), len(self.rows))

    def test_generated_data_passes(self):
        self.assertEqual([r for r in self.rows if r.verdict == "FAIL"], [])

    def test_expected_items_present(self):
        items = " | ".join(r.item for r in self.rows)
        for word in ("성별", "채널", "가입금액", "특약", "평균 가입나이", "사망 건수", "보험료",
                     "자산", "13~24회차"):
            self.assertIn(word, items)
        for cohort in ("2020년 하반기", "2021년", "2022년", "2023년", "2024년"):
            for k in (13, 25):
                self.assertEqual(sum(f"{k}회차 유지율" in r.item and cohort in r.item
                                     for r in self.rows), 1, (cohort, k))
        self.assertEqual(sum("월보험료" in r.item for r in self.rows), len(params.PREMIUM_ANCHORS))
        self.assertEqual(sum(r.item.startswith("자산") for r in self.rows), len(params.ASSET_MIX))

    def test_attributes_are_judged_on_new_contracts(self):
        with open(ROOT / "data" / "full1000-control" / "contracts.csv", encoding="utf-8") as f:
            new = [r for r in csv.DictReader(f) if r["issue_date"] >= "2020-07-01"]
        self.assertEqual(len(new), 550)
        rows = {r.item: r for r in self.rows if r.section == compare.ATTR}
        shares = [r for r in rows.values() if r.outside_95 is not None]
        self.assertEqual(len(shares), 12)
        for r in shares:
            self.assertRegex(r.generated, r"^\d+\.\d% \(\d+/550\)", r.item)
        men = sum(r["sex"] == "M" for r in new)
        self.assertIn(f"({men}/550)", rows["성별 — 남"].generated)
        mean = sum(int(r["entry_age"]) for r in new) / 550
        self.assertTrue(rows["평균 가입나이"].generated.startswith(f"{mean:.2f}세"))

    def test_bonferroni_confidence(self):
        judged = [r for r in self.rows if r.outside_95 is not None]
        self.assertEqual(len(judged), 22)
        # 성별 행: n=550, p=0.6, 양쪽 꼬리 0.025/22
        half = NormalDist().inv_cdf(1 - 0.025 / 22) * math.sqrt(0.6 * 0.4 / 550)
        row = next(r for r in judged if r.item == "성별 — 남")
        self.assertEqual(row.verdict_interval, f"{0.6 - half:.1%} ~ {0.6 + half:.1%}")

    def test_verdict_interval_contains_plain_interval(self):
        judged = [r for r in self.rows if r.outside_95 is not None]
        self.assertGreater(len(judged), 1)
        for r in judged:
            self.assertTrue(r.interval_95 and r.verdict_interval, r.item)
            self.assertIn(r.verdict, ("PASS", "FAIL"), r.item)
            if r.verdict == "FAIL":
                self.assertTrue(r.outside_95, r.item)

    def test_unobservable_cohort_and_shift_are_not_judged(self):
        for row in self.rows:
            if ("25회차 유지율" in row.item and "2024년" in row.item) or "13~24회차" in row.item:
                self.assertEqual(row.verdict, "비교불가", row.item)

    def test_shift_statement_holds(self):
        # 문서는 실제 증가가 배수가 뜻하는 평균 증가보다 작다고 적는다
        control, shifted = (compare.load_contracts(ROOT / "data" / f"full1000-{v}")
                            for v in ("control", "shifted"))
        counts = [compare.shift_counts(c) for c in (control, shifted)]
        year1, year2 = (name for name, *_ in compare.SHIFT_YEARS)
        self.assertEqual([[c[g, y] for c in counts] for g in ("GA", "그 밖") for y in (year1, year2)],
                         [[12, 13], [4, 4], [12, 13], [7, 10]])
        base, moved, *_ = compare.shift_expectation(control)
        extra = sum(moved.values()) - sum(base.values())
        self.assertLess(sum(counts[1].values()) - sum(counts[0].values()), extra)

    def test_markdown_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "comparison.md"
            write_markdown(self.rows, path)
            fresh = path.read_bytes()
        self.assertEqual(fresh, COMMITTED.read_bytes(), "python3 compare.py를 다시 실행한다")
        text = COMMITTED.read_text(encoding="utf-8").replace("\\~", "~")   # 물결표는 이스케이프한다
        self.assertIn("1,000건은 표본이 작아 구간 판정", text.split("\n## ")[0])
        for row in self.rows:
            self.assertIn(row.item, text)


if __name__ == "__main__":
    unittest.main()
