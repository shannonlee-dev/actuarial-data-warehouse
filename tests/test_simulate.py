import random
import unittest
from unittest import mock
from dataclasses import replace
from datetime import date, time, timedelta

from generator import params
from generator.calendar import add_months, due_date, lapse_date
from generator.lifetable import qx
from generator.policies import sample_policy
from generator.simulate import (SAME_DAY_ORDER, Event, SimResult, Txn, claim_lag_months,
                                monthly_death_prob, monthly_lapse_prob, simulate)

_RANK = {t: i for i, t in enumerate(SAME_DAY_ORDER)}
_TERMINAL = {"lapse", "surrender", "death", "maturity"}
_N = 2000


def _random_date(rng, lo, hi):
    return lo + timedelta(days=rng.randrange((hi - lo).days + 1))


def _sample(n, seed="sim-test"):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        issue = _random_date(rng, params.PRODUCT_LAUNCH, params.WINDOW_END)
        out.append(sample_policy(rng, f"{i:012d}", issue))
    return out


_CACHE = {}


def _runs():
    """2,000건 표본의 control·shifted 결과(테스트 사이 공유)."""
    if not _CACHE:
        policies = _sample(_N)
        _CACHE["policies"] = policies
        _CACHE["control"] = [simulate(p, f"t:{p.policy_id}", "control") for p in policies]
        _CACHE["shifted"] = [simulate(p, f"t:{p.policy_id}", "shifted") for p in policies]
    return _CACHE["policies"], _CACHE["control"], _CACHE["shifted"]


def _due_index(p, d):
    """d가 p의 납입기일이면 그 회차, 아니면 None."""
    k = (d.year - p.issue_date.year) * 12 + d.month - p.issue_date.month + 1
    return k if k >= 1 and due_date(p.issue_date, k) == d else None


def _missed_due(p, lapse_event_date):
    """lapse_date(D) == 실효일인 납입기일 D(한 달에 납입기일은 하나)."""
    hits = [k for k in range(1, p.term_months + 2)
            if lapse_date(due_date(p.issue_date, k)) == lapse_event_date]
    assert len(hits) == 1, hits
    return hits[0]


class TestRates(unittest.TestCase):
    def setUp(self):
        self.p = sample_policy(random.Random("rate"), "000000000001", date(2020, 10, 5))

    def test_rates_match_params(self):
        p = replace(self.p, channel="captive")
        sales_2020 = next(m for lo, hi, m in params.SALES_YEAR_MULT if hi == 2021)
        self.assertEqual(monthly_lapse_prob(p, 15, date(2022, 1, 1), "control"),
                         .026 * sales_2020 * params.CHANNEL_PEAK_MULT["captive"])
        ga = replace(self.p, channel="GA", issue_date=date(2022, 8, 10))
        start = due_date(ga.issue_date, 13)
        self.assertEqual(start, date(2023, 8, 10))
        control = monthly_lapse_prob(ga, 13, start, "control")
        self.assertEqual(monthly_lapse_prob(ga, 13, start, "shifted"), control * 1.6)
        other = replace(ga, channel="TM")
        self.assertEqual(monthly_lapse_prob(other, 13, start, "shifted"),
                         monthly_lapse_prob(other, 13, start, "control") * 1.2)
        # 13~24회차 밖이거나 SHIFT 기간 밖이면 변화 없음
        self.assertEqual(monthly_lapse_prob(ga, 25, start, "shifted"),
                         monthly_lapse_prob(ga, 25, start, "control"))
        self.assertEqual(monthly_lapse_prob(ga, 13, date(2023, 6, 30), "shifted"),
                         monthly_lapse_prob(ga, 13, date(2023, 6, 30), "control"))

    def test_paid_up_lapse_rate(self):
        p = replace(self.p, pay_months=120, term_months=240)
        expected = 1 - (1 - params.PAID_UP_ANNUAL_LAPSE) ** (1 / 12)
        for variant in ("control", "shifted"):
            self.assertEqual(monthly_lapse_prob(p, 121, date(2024, 1, 1), variant), expected)

    def test_death_prob_formula(self):
        p = self.p
        for k, start in ((1, date(2020, 10, 5)), (30, date(2023, 3, 5)), (61, date(2025, 10, 5))):
            year = (k - 1) // 12 + 1
            select = min(1.0, params.SELECT_START
                         + (1 - params.SELECT_START) * (year - 1) / (params.SELECT_YEARS - 1))
            suicide = params.SUICIDE_UPLIFT if k > params.SUICIDE_EXCLUSION_MONTHS else 1.0
            annual = (qx(start.year, p.sex, p.entry_age + (k - 1) // 12)
                      * params.ACTUAL_MORTALITY_MULT * select * suicide)
            self.assertAlmostEqual(monthly_death_prob(p, k, start),
                                   1 - (1 - annual) ** (1 / 12), places=15)

    def test_claim_lag_distribution(self):
        rng = random.Random("lag")
        lags = [claim_lag_months(rng.random()) for _ in range(10_000)]
        share = sum(lag <= 0 for lag in lags) / len(lags)
        self.assertAlmostEqual(share, .29, delta=.03)
        self.assertEqual(claim_lag_months(.29), 0)
        self.assertAlmostEqual(claim_lag_months(.495), 0.5)
        self.assertAlmostEqual(claim_lag_months(.97), 9.0)
        self.assertEqual(claim_lag_months(1.0), 36)


class TestSimulate(unittest.TestCase):
    def test_deterministic(self):
        p = _sample(1, "det")[0]
        for variant in ("control", "shifted"):
            a = simulate(p, "seed-1", variant)
            b = simulate(p, "seed-1", variant)
            self.assertIsInstance(a, SimResult)
            self.assertEqual(a, b)
        # 시드가 다르면 대개 결과가 다르다
        policies = _sample(50, "det2")
        self.assertTrue(any(simulate(p, "a", "control") != simulate(p, "b", "control")
                            for p in policies))

    def test_variant_identity_outside_shift(self):
        policies, control, shifted = _runs()
        lo, hi, _ = params.SHIFT
        identical = 0
        for p, c, s in zip(policies, control, shifted):
            starts = [due_date(p.issue_date, k) for k in range(13, 25)]
            if any(lo <= d <= hi for d in starts):
                continue
            identical += 1
            self.assertEqual(c, s, p.policy_id)
        self.assertGreater(identical, 1000)
        self.assertTrue(any(c != s for c, s in zip(control, shifted)))

    def test_event_order_rules(self):
        policies, control, shifted = _runs()
        violations = []
        for p, res in [*zip(policies, control), *zip(policies, shifted)]:
            violations += self._check(p, res)
        self.assertEqual(violations, [])

    def _check(self, p, res):
        bad = []
        pid = p.policy_id
        events = res.events
        keyed = sorted(events, key=lambda e: (e.event_date, _RANK[e.event_type]))
        if keyed != events:
            bad.append((pid, "events not in (date, type) order"))
        ids = [e.event_id for e in events]
        if ids != [f"{pid}-{i:04d}" for i in range(1, len(events) + 1)]:
            bad.append((pid, "event ids not dense", ids))
        if not events or events[0].event_type != "issue" or events[0].event_date != p.issue_date:
            bad.append((pid, "first event is not issue"))
        if sum(e.event_type == "issue" for e in events) != 1:
            bad.append((pid, "issue count"))
        last_prem_due = due_date(p.issue_date, p.pay_months)
        exit_event = None       # 마지막으로 적용된 종료 사건
        for i, e in enumerate(events):
            if e.policy_id != pid:
                bad.append((pid, "policy_id", e))
            if e.event_date < p.issue_date:
                bad.append((pid, "event before issue", e))
            if e.loaded_at.date() < e.event_date:
                bad.append((pid, "loaded before event", e))
            if e.loaded_at.tzinfo is None or e.loaded_at.utcoffset() != timedelta(hours=9):
                bad.append((pid, "loaded_at not KST", e))
            if e.event_type != "issue":
                if not (params.WINDOW_START <= e.event_date <= params.WINDOW_END):
                    bad.append((pid, "outside window", e))
                if e.loaded_at > params.EXTRACT_AT:
                    bad.append((pid, "loaded after extract", e))
            if e.event_type == "premium":
                k = _due_index(p, e.event_date)
                if k is None or k > p.pay_months or e.event_date > last_prem_due:
                    bad.append((pid, "premium not on a due date within pay period", e))
            if e.event_type == "maturity" and e.event_date != p.maturity_date:
                bad.append((pid, "maturity date", e))
            if e.event_type == "paid_up":
                if p.pay_months >= p.term_months or e.event_date < last_prem_due + timedelta(1):
                    bad.append((pid, "paid_up", e))
            if (e.cause is not None) != (e.event_type == "death"):
                bad.append((pid, "cause", e))
            if exit_event is not None:
                # 실효 뒤에는 부활만 온다. 부활로 마지막 기일까지 낸 계약은 같은 날 납입완료가
                # 부활 바로 앞에 정렬된다(같은 날 순서 paid_up < reinstatement).
                nxt = events[i + 1] if i + 1 < len(events) else None
                paid_up_on_reinstatement = (
                    e.event_type == "paid_up" and nxt is not None
                    and nxt.event_type == "reinstatement" and nxt.event_date == e.event_date)
                if exit_event.event_type != "lapse" or not (
                        e.event_type == "reinstatement" or paid_up_on_reinstatement):
                    bad.append((pid, "event after exit", exit_event, e))
            if e.event_type in _TERMINAL:
                exit_event = e
            elif e.event_type == "reinstatement":
                if exit_event is None and e.event_date >= params.WINDOW_START + timedelta(400):
                    bad.append((pid, "reinstatement without lapse", e))
                exit_event = None
        # 실효: 미납 기일 D부터 실효일 전까지 수납이 없고, 부활 뒤 수납은 부활일 다음 기일부터
        for i, e in enumerate(events):
            if e.event_type != "lapse":
                continue
            d_idx = _missed_due(p, e.event_date)
            missed = due_date(p.issue_date, d_idx)
            if any(x.event_type == "premium" and missed <= x.event_date <= e.event_date
                   for x in events):
                bad.append((pid, "premium in grace", e))
            if not d_idx <= p.pay_months:
                bad.append((pid, "lapse after pay period", e))
        # 거래
        by_id = {e.event_id: e for e in events}
        prem = p.monthly_premium_krw
        for t in res.txns:
            e = by_id.get(t.event_id)
            if e is None:
                bad.append((pid, "txn without emitted event", t))
                continue
            ok = {("premium", "premium"): t.amount_krw == prem,
                  ("death", "death_benefit"): t.amount_krw == p.sum_insured_krw,
                  ("death", "adb_benefit"): (e.cause == "accident"
                                            and t.amount_krw == p.rider_sum_insured_krw > 0),
                  ("surrender", "surrender_value"): t.amount_krw == 0,
                  ("reinstatement", "arrears_premium"): (t.amount_krw > 0
                                                         and t.amount_krw % prem == 0),
                  }.get((e.event_type, t.item), False)
            if not ok:
                bad.append((pid, "bad txn", e, t))
        if len({(t.event_id, t.item) for t in res.txns}) != len(res.txns):
            bad.append((pid, "duplicate txn key"))
        need = {e.event_id for e in events if e.event_type in ("premium", "death", "reinstatement")}
        have = {t.event_id for t in res.txns}
        if not need <= have:
            bad.append((pid, "event without txn", need - have))
        # 유지 여부: 관찰 시작 전날 기준
        if p.issue_date >= params.WINDOW_START and res.alive_at_window_start:
            bad.append((pid, "alive before issue"))
        return bad

    def test_some_of_every_event_type(self):
        _, control, _ = _runs()
        kinds = {e.event_type for r in control for e in r.events}
        self.assertEqual(kinds, set(SAME_DAY_ORDER))

    def test_death_mechanics(self):
        """사망률을 크게 키워 사망 사례를 많이 만든다(실제 배수로는 2,000건에 몇 건뿐)."""
        policies = _sample(600, "death")
        deaths = []
        # 배수 20이면 표본의 최고 도달 나이(76세)에서도 연 사망률이 1을 넘지 않는다
        with mock.patch.object(params, "ACTUAL_MORTALITY_MULT", 20.0):
            for p in policies:
                for n in range(5):
                    res = simulate(p, f"d{n}:{p.policy_id}", "control")
                    self.assertEqual(self._check(p, res), [])
                    deaths += [(p, res, e) for e in res.events if e.event_type == "death"]
        self.assertGreater(len(deaths), 100)
        accidents = [d for d in deaths if d[2].cause == "accident"]
        self.assertTrue(0.03 < len(accidents) / len(deaths) < 0.2, len(accidents))
        same_day_lag = 0
        for p, res, e in deaths:
            k = max(j for j in range(1, p.term_months + 1) if due_date(p.issue_date, j) <= e.event_date)
            self.assertLess(e.event_date, due_date(p.issue_date, k + 1))
            self.assertEqual(e.loaded_at.time(), time(10, 0))
            same_day_lag += (e.loaded_at.date() - e.event_date).days <= 6
            items = {t.item: t.amount_krw for t in res.txns if t.event_id == e.event_id}
            expected = {"death_benefit": p.sum_insured_krw}
            if e.cause == "accident" and p.rider_sum_insured_krw:
                expected["adb_benefit"] = p.rider_sum_insured_krw
            self.assertEqual(items, expected)
            self.assertIs(e, res.events[-1])
        # 지연 0개월이 29%이고 그다음 구간도 짧으므로, 일주일 안 적재가 꽤 있다
        self.assertGreater(same_day_lag / len(deaths), 0.2)

    def test_alive_flag_matches_pre_window_history(self):
        """관찰 시작 전에 사망·해약·만기·부활 없는 실효가 있었으면 유지가 아니다.

        출력에서는 관찰 전 사건이 빠지므로, 같은 계약을 관찰 시작 전에 끝난 것으로 볼
        근거는 유지 플래그뿐이다. 유지 계약이면 관찰 기간 첫 수납이 기대되는 자리에서 수납
        또는 종료가 보여야 한다.
        """
        policies, control, _ = _runs()
        pre = [(p, r) for p, r in zip(policies, control) if p.issue_date < params.WINDOW_START]
        alive = sum(r.alive_at_window_start for _, r in pre)
        self.assertGreater(alive, len(pre) * 0.3)
        self.assertLess(alive, len(pre))
        for p, r in pre:
            if not r.alive_at_window_start:
                # 유지가 아니면 관찰 기간 안에 부활 말고는 아무 사건도 오지 않는다(issue 제외)
                kinds = [e.event_type for e in r.events[1:]]
                if kinds and kinds[0] != "reinstatement":
                    self.fail((p.policy_id, kinds[:3]))

    def test_lapse_and_arrears(self):
        found = 0
        for n in range(400):
            policies = _sample(50, f"arrears-{n}")
            for p in policies:
                res = simulate(p, f"a:{n}:{p.policy_id}", "control")
                found += self._check_reinstatement(p, res)
            if found >= 3:
                break
        self.assertGreaterEqual(found, 3)

    def _check_reinstatement(self, p, res):
        ev = res.events
        checked = 0
        for i, e in enumerate(ev):
            if e.event_type != "reinstatement" or i < 2 or ev[i - 1].event_type != "lapse":
                continue
            lapse = ev[i - 1]
            prior = [x for x in ev[:i - 1] if x.event_type == "premium"]
            if not prior:
                continue
            k_paid = _due_index(p, prior[-1].event_date)
            missed = due_date(p.issue_date, k_paid + 1)
            self.assertEqual(lapse.event_date, lapse_date(missed))
            reinst = e.event_date
            self.assertGreaterEqual(reinst, add_months(lapse.event_date, 1))
            self.assertLessEqual(reinst, add_months(lapse.event_date, 12))
            count = sum(1 for k in range(k_paid + 1, p.pay_months + 1)
                        if due_date(p.issue_date, k) <= reinst)
            arrears = [t for t in res.txns if t.event_id == e.event_id]
            self.assertEqual(arrears, [Txn(e.event_id, "arrears_premium",
                                           count * p.monthly_premium_krw)])
            nxt = [x for x in ev[i + 1:] if x.event_type == "premium"]
            if nxt:
                first = _due_index(p, nxt[0].event_date)
                self.assertGreater(nxt[0].event_date, reinst)
                self.assertLessEqual(due_date(p.issue_date, first - 1), reinst)
            checked += 1
        return checked

    def test_reinstated_after_last_due_becomes_paid_up(self):
        """부활일이 마지막 납입기일 뒤면 미납분은 마지막 기일까지이고 같은 날 납입완료다."""
        found = 0
        for p in _sample(400, "rpu"):
            q = replace(p, issue_date=date(2021, 3, 10), pay_months=24)
            for n in range(10):
                res = simulate(q, f"r{n}:{p.policy_id}", "control")
                self.assertEqual(self._check(q, res), [])
                ev = res.events
                for i, e in enumerate(ev):
                    if e.event_type == "reinstatement" and ev[i - 1].event_type == "paid_up":
                        last_due = due_date(q.issue_date, q.pay_months)
                        self.assertEqual(ev[i - 1].event_date,
                                         max(e.event_date, last_due + timedelta(1)))
                        missed = _missed_due(q, ev[i - 2].event_date)
                        arrears = [t.amount_krw for t in res.txns if t.event_id == e.event_id]
                        self.assertEqual(arrears,
                                         [(q.pay_months - missed + 1) * q.monthly_premium_krw])
                        self.assertFalse(any(x.event_type == "premium" for x in ev[i:]))
                        found += 1
        self.assertGreater(found, 0)

    def test_maturity_wins_over_lapse_in_grace(self):
        """마지막 기일을 못 내 실효일이 만기 뒤로 가면 실효 없이 만기로 끝난다."""
        found = 0
        for p in _sample(400, "mat"):
            q = replace(p, issue_date=date(2015, 3, 20), term_months=120, pay_months=120)
            for n in range(10):
                res = simulate(q, f"m{n}:{p.policy_id}", "control")
                self.assertEqual(self._check(q, res), [])
                if res.events[-1].event_type != "maturity":
                    continue
                self.assertEqual(res.events[-1].event_date, date(2025, 3, 20))
                # 납입 중이면 120회차 기일에 반드시 수납이 있다. 119회차 수납 바로 뒤가 만기면
                # 119회차에 실효가 결정돼 유예 중에 만기가 온 것이다.
                before = res.events[-2]
                if (before.event_type, before.event_date) == ("premium",
                                                              due_date(q.issue_date, 119)):
                    found += 1
        self.assertGreater(found, 0)

    def test_shift_raises_13_24_lapses(self):
        rng = random.Random("shift")
        counts = {"control": 0, "shifted": 0}
        for i in range(3000):
            issue = _random_date(rng, date(2023, 7, 1), date(2024, 6, 30))
            p = replace(sample_policy(rng, f"{i:012d}", issue), channel="GA")
            lo, hi = due_date(issue, 13), due_date(issue, 25)
            for variant in counts:
                res = simulate(p, f"s:{i}", variant)
                counts[variant] += sum(
                    1 for e in res.events
                    if (e.event_type == "surrender" and lo <= e.event_date < hi)
                    or (e.event_type == "lapse"
                        and lo < due_date(issue, _missed_due(p, e.event_date)) <= hi))
        self.assertGreater(counts["shifted"], counts["control"] * 1.2, counts)

    def test_dataclasses(self):
        p = _sample(1, "dc")[0]
        res = simulate(p, "dc", "control")
        self.assertIsInstance(res.events[0], Event)
        with self.assertRaises(Exception):
            res.events[0].event_type = "x"
        self.assertEqual(res.events[0].event_id, f"{p.policy_id}-0001")
        self.assertIsInstance(res.alive_at_window_start, bool)

    def test_bad_variant(self):
        p = _sample(1, "bv")[0]
        with self.assertRaises(ValueError):
            simulate(p, "x", "Shifted")


if __name__ == "__main__":
    unittest.main()
