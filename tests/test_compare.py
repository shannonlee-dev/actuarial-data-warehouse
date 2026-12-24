import contextlib
import csv
import inspect
import io
import math
import tempfile
import unittest
from collections import Counter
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
from generator.dataset import iter_dataset, write_dataset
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

    def test_exact_quantiles_for_large_n(self):
        n, confidence = 55_000, 1 - 0.05 / 24
        for c in (0.95, confidence):
            got = [x * n for x in binomial_interval(n, 0.00005, c)]
            for a, b in zip(got, poisson_interval(2.75, c)):
                self.assertLessEqual(abs(a - b), 1 + 1e-9, c)
        # n=1000, p=0.002은 누적확률을 정수 조합으로 직접 더한 기준값과 같아야 한다
        cdf, total = [], 0.0
        for x in range(1001):
            total += math.comb(1000, x) * 0.002 ** x * 0.998 ** (1000 - x)
            cdf.append(total)
        for c in (0.95, confidence):
            tail = (1 - c) / 2
            want = tuple(next(x for x, v in enumerate(cdf) if v >= q) / 1000
                         for q in (tail, 1 - tail))
            self.assertEqual(binomial_interval(1000, 0.002, c), want)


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


def shift_rows(got, want, sd=10.0):
    """합계만 있는 가짜 실제값·기대값(대조, 변화)으로 만든 변화 표본 행."""
    cell = compare.SHIFT_CELLS[0]
    rows = compare._shift_rows(
        tuple(Counter({cell: x}) for x in got),
        compare.ShiftExpectation(*(Counter({cell: x}) for x in want), 5.0, sd, sd))
    return [r if isinstance(r, compare.CompareRow) else r.judge(1 - 0.05 / 24) for r in rows]


class ShiftJudgementTest(unittest.TestCase):
    TOTALS = ["13~24회차 종료 수 — 합계(대조 표본)", "13~24회차 종료 수 — 합계(변화 표본)",
              "13~24회차 종료 수 — 변화 감지"]

    def test_shift_power(self):
        for means, lo, hi in (((30.3, 40.4), 0.22, 0.23), ((182, 243), 0.83, 0.85),
                              ((3029, 4044), 0.999, 1.0)):
            self.assertTrue(lo < compare.shift_power(*means) <= hi, means)
        self.assertEqual(compare.shift_power(0, 0), 0)      # 13~24회차가 없는 아주 작은 표본

    def test_shift_is_judged_only_with_power(self):
        # 대조 100건이면 변화 143건은 검정력 79%, 145건은 81%다
        self.assertLess(compare.shift_power(100, 143), 0.80)
        self.assertGreater(compare.shift_power(100, 145), 0.80)
        off, on = shift_rows((100, 143), (100, 143)), shift_rows((100, 145), (100, 145))
        self.assertEqual([r.item for r in off[4:]], ["13~24회차 종료 수 — 합계"])
        self.assertEqual({(r.verdict, r.outside_95) for r in off}, {("비교불가", None)})
        self.assertEqual([r.item for r in on[4:]], self.TOTALS)
        self.assertEqual({(r.verdict, r.outside_95) for r in on[:4]}, {("비교불가", None)})
        for power, count in ((0.80, 7), (0.7999, 5)):       # 80%이면 판정한다
            with mock.patch.object(compare, "shift_power", lambda *_: power):
                self.assertEqual(len(shift_rows((100, 145), (100, 145))), count)

    def test_power_uses_expected_not_actual_counts(self):
        self.assertEqual(len(shift_rows((100, 300), (100, 143))), 5)
        self.assertEqual(len(shift_rows((100, 100), (100, 145))), 7)

    def test_totals_use_normal_interval(self):
        # 표준편차 10건: 95% 구간 ±19.6건, 24행일 때 판정 구간 ±30.8건
        def verdicts(got):
            return [(r.verdict, r.outside_95) for r in shift_rows(got, (200, 280))[4:6]]
        self.assertEqual(verdicts((219, 261)), [("PASS", False)] * 2)
        self.assertEqual(verdicts((230, 250)), [("PASS", True)] * 2)
        self.assertEqual(verdicts((231, 249)), [("FAIL", True)] * 2)

    def test_detection_needs_three_standard_deviations(self):
        def detection(actual, control_mean):
            return shift_rows((200, actual), (control_mean, 300))[-1]
        self.assertEqual(detection(230, 200).verdict, "PASS")       # z = 3
        self.assertEqual(detection(230, 200.1).verdict, "FAIL")     # z = 2.99
        self.assertIn("2.99배", detection(230, 200.1).generated)
        # 반올림으로 기준을 넘은 것처럼 보이면 안 된다
        self.assertNotIn("3.00배", detection(230, 200.01).generated)
        self.assertIsNone(detection(230, 200).outside_95)           # 본페로니 행 수에 넣지 않는다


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
        contracts = [
            contract(policy(first), ("lapse", lapse_date(due_date(first, 4))), paid=[1, 2, 3]),
            contract(policy(second), ("death", date(2025, 6, 25)), paid=[1])]
        spec = compare._death_spec(contracts, compare.expected_deaths(contracts))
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
        cls.sample, cls.rows = compare.build(*compare.SMALL_DIRS)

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

    def test_small_table_is_byte_identical(self):
        rows = build_rows()
        self.assertEqual(rows, self.rows)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "comparison.md"
            write_markdown(rows, path, self.sample)
            fresh = path.read_bytes()
        self.assertEqual(fresh, COMMITTED.read_bytes(), "python3 compare.py를 다시 실행한다")
        text = COMMITTED.read_text(encoding="utf-8").replace("\\~", "~")   # 물결표는 이스케이프한다
        self.assertIn("1,000건은 표본이 작아 구간 판정", text.split("\n## ")[0])
        for row in self.rows:
            self.assertIn(row.item, text)


def rendered(rows, sample):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "x.md"
        write_markdown(rows, path, sample)
        return path.read_text(encoding="utf-8").replace("\\~", "~")


class OtherSampleTest(unittest.TestCase):
    """커밋된 1,000건이 아닌 표본. 계약 200건 한 쌍을 임시 폴더에 만들어 쓴다."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.dirs = tuple(cls.root / f"trial-{v}" for v in ("control", "shifted"))
        for folder, variant in zip(cls.dirs, ("control", "shifted")):
            write_dataset(iter_dataset(90, 110, 990020, variant), folder, "trial-v1")
        cls.sample, cls.rows = compare.build(*cls.dirs)
        # 큰 표본일 때의 글: 기대값과 판정 행만 큰 값으로 바꾼다
        cls.large = cls.sample._replace(total=200_000, new=110_000, power=0.9999,
                                        expected_deaths={"M": 200.0, "F": 100.0},
                                        actual_deaths={"M": 211, "F": 87})

    def large_rows(self, got):
        others = [r for r in self.rows if r.section != compare.SHIFTED and r.verdict != "FAIL"]
        return others + shift_rows(got, (3000, 4000), sd=55.0)

    def test_large_table_has_no_small_sample_claims(self):
        self.assertEqual((self.sample.total, self.sample.new), (200, 110))
        texts = {"작은 표본": rendered(self.rows, self.sample),
                 "큰 표본": rendered(self.large_rows((3000, 4000)), self.large)}
        for name, text in texts.items():
            for claim in ("1,000건", "550건", "450건", "13000", "몇 건뿐",
                          "실제로 늘어난 종료 수는"):
                self.assertNotIn(claim, text, name)
            for folder in self.dirs:
                self.assertIn(folder.name, text, name)
            self.assertIn("/110)", text, name)
        for count in ("계약 200건", "가입한 110건", "나머지 90건", "전체 200건"):
            self.assertIn(count, texts["작은 표본"])
        for count in ("계약 200,000건", "가입한 110,000건", "나머지 90,000건"):
            self.assertIn(count, texts["큰 표본"])

    def test_death_text_follows_expected_deaths(self):
        small, large = (" ".join(compare._notes(s)[compare.DEATH])
                        for s in (self.sample, self.large))
        self.assertIn("분석할 수는 없다", small)
        # 기대 300건: 1.96/√300 = 11%, 남 200건 14%, 여 100건 20%, 가입나이 47개로 나누면 6.4건
        for part in ("300건", "약 11%", "200건", "약 14%", "100건", "약 20%", "6.4건",
                     "나이별 사망률은 볼 수 없다"):
            self.assertIn(part, large)
        # 실제 건수는 정보로만 보인다
        for part in ("남자 211건", "여자 87건", "판정하지 않는다"):
            self.assertIn(part, large)

    def test_actual_deaths_by_sex(self):
        men = policy(date(2021, 1, 10))
        women = replace(men, sex="F")
        contracts = [contract(men, ("death", date(2022, 1, 1))), contract(men),
                     contract(men, ("death", date(2022, 1, 1))),
                     contract(women, ("death", date(2022, 1, 1))),
                     contract(women, ("surrender", date(2022, 1, 1)))]
        self.assertEqual(compare.actual_deaths(contracts), {"M": 2, "F": 1})
        self.assertEqual(compare.actual_deaths(contracts[1:2]), {"M": 0, "F": 0})
        # 성별 합계가 표의 사망 건수와 같다
        row = next(r for r in self.rows if r.section == compare.DEATH)
        self.assertEqual(row.generated, f"{sum(self.sample.actual_deaths.values())}건")

    def test_shift_text_follows_power(self):
        off, on = (" ".join(compare._notes(s)[compare.SHIFTED])
                   for s in (self.sample, self.large))
        self.assertIn("합계를 판정하지 않는다", off)
        self.assertNotIn("PASS", off)
        for power, part in ((0.7999, "79.9%라서 합계를 판정하지 않는다"),
                            (0.80, "80.0%라서 합계를 판정한다"),
                            (0.9999, "99.9% 이상이라서 합계를 판정한다"),
                            (1.0, "99.9% 이상이라서 합계를 판정한다")):
            notes = compare._notes(self.sample._replace(power=power))[compare.SHIFTED]
            self.assertIn(part, " ".join(notes))
        for part in ("합계를 판정한다", "80%", "실제 정기보험", "서로 다른 두 번의 확인이 아니다"):
            self.assertIn(part, on)

    def test_expected_column_is_explained_per_table(self):
        # 큰 표에는 대조 합계와 변화 감지 행이 있어 "배수가 뜻하는 평균"이라고만 하면 틀린다
        old = "목표·기대값 칸은 배수가 뜻하는 평균이다"
        detection = "변화 감지 행의 이 칸에는 대조 표본의 기대값"
        committed = compare.Sample(*compare.SMALL_DIRS, 1000, 550, {"M": 1.0, "F": 0.6},
                                   {"M": 2, "F": 1}, 0.2)
        texts = [" ".join(compare._notes(s)[compare.SHIFTED])
                 for s in (committed, self.sample, self.large)]
        self.assertEqual([old in t for t in texts], [True, False, False])
        self.assertEqual(["월 사망·해지 확률로 계산한 기대 종료 수" in t for t in texts],
                         [False, True, True])
        self.assertEqual([detection in t for t in texts], [False, False, True])

    def test_judged_shift_totals_widen_every_interval(self):
        # 판정 여부를 가르는 검정력만 바꾸고 나머지는 build()를 그대로 지난다
        with mock.patch.object(compare, "shift_power", return_value=0.9):
            sample, rows = compare.build(*self.dirs)
        before, after = ([r for r in x if r.outside_95 is not None] for x in (self.rows, rows))
        m = len(after)
        self.assertEqual(m, len(before) + 2)
        self.assertEqual([r.item for r in after if r.section == compare.SHIFTED],
                         ShiftJudgementTest.TOTALS[:2])
        confidence = 1 - 0.05 / m
        self.assertNotEqual(f"{confidence:.2%}", f"{1 - 0.05 / len(before):.2%}")
        summary = rendered(rows, sample).split("## 요약")[1].split("\n## ")[0]
        self.assertIn(f"구간으로 판정한 행은 {m}개다", summary)
        self.assertIn(f"신뢰수준을 {confidence:.2%}로", summary)
        # 다른 절의 판정 구간도 늘어난 행 수로 계산한다
        half = NormalDist().inv_cdf(1 - 0.025 / m) * math.sqrt(0.6 * 0.4 / 110)
        men = next(r for r in after if r.item == "성별 — 남")
        self.assertEqual(men.verdict_interval, f"{0.6 - half:.1%} ~ {0.6 + half:.1%}")

    def test_summary_says_shift_totals_move_together(self):
        pointer = "두 행은 계약과 난수를 함께 써서 같이 움직인다"
        def summary(rows, sample):
            return rendered(rows, sample).split("## 요약")[1].split("\n## ")[0]
        both_out = self.large_rows((3400, 3100))
        self.assertIn("기대보다 많다", summary(both_out, self.large))
        self.assertIn(pointer, summary(both_out, self.large))
        self.assertNotIn(pointer, COMMITTED.read_text(encoding="utf-8"))
        # 합계를 판정하지 않은 표에는 그 두 행이 없다
        many_out = [replace(r, outside_95=True) if r.outside_95 is not None else r
                    for r in self.rows]
        self.assertIn("기대보다 많다", summary(many_out, self.sample))
        self.assertNotIn(pointer, summary(many_out, self.sample))

    def test_text_stays_true_when_rows_fail(self):
        text = rendered(self.large_rows((3400, 3100)), self.large)      # 세 행 모두 FAIL
        summary = text.split("## 요약")[1].split("\n## ")[0]
        self.assertIn("FAIL 3", summary)
        for item in ShiftJudgementTest.TOTALS:
            self.assertIn(item, summary)
        for claim in ("FAIL이 아니지만", "드물게 나오는"):
            self.assertNotIn(claim, text)
        passed = rendered(self.large_rows((3000, 4000)), self.large)
        self.assertNotIn("FAIL인 행은", passed.split("\n## ")[1])

    def test_large_shares_show_enough_digits(self):
        # n=55,000이면 표준오차가 0.2%p라 소수 첫째 자리로는 구간의 안팎을 읽을 수 없다
        row = compare._Share("절", "항목", 24_200, 55_000, 0.44, "-", "-").judge(0.95)
        self.assertEqual((row.generated, row.expected, row.interval_95),
                         ("44.00% (24,200/55,000)", "44.00%", "43.59% ~ 44.41%"))

    def test_rows_are_read_one_by_one(self):
        self.assertTrue(inspect.isgenerator(compare._read(self.dirs[0] / "events.csv")))

    def run_large(self, dirs, out):
        """(종료 코드, 표준출력, 표준오류)"""
        stdout, stderr, code = io.StringIO(), io.StringIO(), 0
        with (mock.patch.object(compare, "LARGE_DIRS", dirs),
              mock.patch.object(compare, "LARGE_OUT", out),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            try:
                compare.main(["--large"])
            except SystemExit as e:
                code = e.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_large_paths(self):
        self.assertEqual(compare.LARGE_DIRS, tuple(
            ROOT / "var" / "data" / f"full100k-{v}" for v in ("control", "shifted")))
        self.assertEqual(compare.LARGE_OUT, ROOT / "results" / "comparison-100k.md")

    def test_large_needs_data(self):
        before = COMMITTED.read_bytes()
        out = self.root / "missing.md"
        partial = self.root / "partial"     # 쓰다가 멈춘 폴더에는 closes.csv가 없다
        write_dataset(iter_dataset(2, 3, 990021, "shifted"), partial, "trial-v1")
        (partial / "closes.csv").unlink()
        nowhere = self.root / "nowhere"
        for dirs in ((nowhere, nowhere), (self.dirs[0], nowhere), (self.dirs[0], partial)):
            code, _, stderr = self.run_large(dirs, out)
            self.assertEqual(code, 1)
            self.assertIn("python3 generate.py --large", stderr)
            self.assertEqual(len(stderr.splitlines()), 1)
            self.assertFalse(out.exists())
        self.assertEqual(COMMITTED.read_bytes(), before)

    def test_large_writes_its_own_file(self):
        before = COMMITTED.read_bytes()
        out = self.root / "large.md"
        code, stdout, _ = self.run_large(self.dirs, out)
        self.assertEqual(code, 0)
        self.assertIn(str(out), stdout)
        self.assertIn("계약 200건", out.read_text(encoding="utf-8"))
        self.assertEqual(COMMITTED.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
