"""계약 한 건의 월별 사망·해지·실효·부활·만기·납입완료·수납 사건 생성.

1. k회차 월은 `[due_date(k), due_date(k+1))`다. 가입월부터 그 달 시작이 `WINDOW_END`
   이하인 동안, 계약이 끝나지 않았으면 한 달씩 진행한다.
2. 난수 스트림은 호출자의 `seed`만으로 정한다. 월마다 `:sim`에서 정확히 5개(사망, 해지,
   종료 종류, 날짜, 재해 여부)를 꺼낸다. 쓰지 않는 달에도 꺼내서 두 변형(control·shifted)의
   스트림이 어긋나지 않게 한다. 부활 결정은 `:reinst`, 적재 지연은 `:load`에서 꺼낸다.
3. 한 달 안의 결정은 사망이 먼저이고, 사망이 아니면 해지다. 실효가 결정되면 다음 기일 D를
   못 낸 것으로 보고 실효일(`lapse_date(D)`)까지 유예 상태다. 유예 중에는 수납도 결정도 없다.
4. 사건을 모두 만든 뒤 관찰 기간·추출 시각으로 걸러 내고, 남은 사건에 시간순 번호를 붙인다.
"""
import random
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

from generator import params
from generator.calendar import (add_business_days, add_months, due_date, is_business_day,
                                lapse_date, roll_forward)
from generator.lifetable import qx
from generator.policies import Policy

# 같은 날 사건의 적용 순서(closing/close.py·sql/status.sql과 같다)
SAME_DAY_ORDER = ("issue", "premium", "paid_up", "reinstatement", "lapse", "surrender",
                  "death", "maturity")
_RANK = {t: i for i, t in enumerate(SAME_DAY_ORDER)}
_EXITS = frozenset({"lapse", "surrender", "death", "maturity"})
VARIANTS = ("control", "shifted")
CLAIM_TIME = time(10, 0)    # 해약·사망 접수 적재 시각(계획 Task 6 적재 시각 규칙)
_DAYS_PER_MONTH = 30.4      # 청구 지연 개월 → 일(계획 Task 6 적재 시각 규칙)


@dataclass(frozen=True)
class Event:
    event_id: str
    policy_id: str
    event_type: str
    event_date: date
    loaded_at: datetime
    cause: str | None


@dataclass(frozen=True)
class Txn:
    event_id: str
    item: str
    amount_krw: int


@dataclass(frozen=True)
class SimResult:
    alive_at_window_start: bool
    events: list
    txns: list


class _Raw(NamedTuple):
    event_date: date
    event_type: str
    loaded_at: datetime
    cause: str | None = None
    txns: tuple = ()        # ((item, amount_krw), ...)

    @property
    def key(self):
        return self.event_date, _RANK[self.event_type]


# --- 확률 ---

def _select(k: int) -> float:
    year = (k - 1) // 12 + 1
    return min(1.0, params.SELECT_START
               + (1 - params.SELECT_START) * (year - 1) / (params.SELECT_YEARS - 1))


def monthly_death_prob(policy: Policy, k: int, month_start: date) -> float:
    attained = policy.entry_age + (k - 1) // 12
    suicide = params.SUICIDE_UPLIFT if k > params.SUICIDE_EXCLUSION_MONTHS else 1.0
    annual = (qx(month_start.year, policy.sex, attained)
              * params.ACTUAL_MORTALITY_MULT * _select(k) * suicide)
    return 1 - (1 - annual) ** (1 / 12)


def _base_lapse(k: int) -> float:
    for lo, hi, rate in params.BASE_MONTHLY_LAPSE:
        if lo <= k and (hi is None or k <= hi):
            return rate
    raise ValueError(f"보험월 {k}의 기준 해지율이 없다")


def _sales_year_mult(year: int) -> float:
    for lo, hi, mult in params.SALES_YEAR_MULT:
        if (lo is None or lo <= year) and (hi is None or year <= hi):
            return mult
    raise ValueError(f"판매연도 {year}의 배수가 없다")


def _in(value, bounds) -> bool:
    return bounds[0] <= value <= bounds[1]


def monthly_lapse_prob(policy: Policy, k: int, month_start: date, variant: str) -> float:
    """기준 × 판매연도 × 채널 봉우리 × 거시 충격 × 변화 표본, 이 순서로 곱한다.

    납입이 끝난 뒤(k > pay_months)는 연 PAID_UP_ANNUAL_LAPSE의 월 환산값만 쓴다.
    """
    if variant not in VARIANTS:
        raise ValueError(f"variant는 {VARIANTS} 가운데 하나다: {variant!r}")
    if k > policy.pay_months:
        return 1 - (1 - params.PAID_UP_ANNUAL_LAPSE) ** (1 / 12)
    rate = _base_lapse(k)
    rate *= _sales_year_mult(policy.issue_date.year)
    if _in(k, params.CHANNEL_PEAK_MONTHS):
        rate *= params.CHANNEL_PEAK_MULT[policy.channel]
    if _in(month_start, params.MACRO_SHOCK[:2]):
        rate *= params.MACRO_SHOCK[2]
    if variant == "shifted" and _in(k, params.SHIFT_MONTHS) and _in(month_start, params.SHIFT[:2]):
        mults = params.SHIFT[2]
        rate *= mults["GA"] if policy.channel == "GA" else mults["other"]
    return rate


def claim_lag_months(u: float) -> float:
    """CLAIM_LAG_CDF 역변환. 첫 누적비율 이하이면 0개월, 그 위는 구간 선형 보간."""
    cdf = params.CLAIM_LAG_CDF
    if u <= cdf[0][1]:
        return cdf[0][0]
    for (m0, c0), (m1, c1) in zip(cdf, cdf[1:]):
        if u <= c1:
            return m0 + (u - c0) / (c1 - c0) * (m1 - m0)
    return cdf[-1][0]


# --- 적재 시각 ---

def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=params.KST)


def _batch(event_date: date) -> datetime:
    """다음 영업일 일 배치."""
    return _at(add_business_days(event_date, 1), params.BATCH_TIME)


def _claim(base: date, load: random.Random) -> datetime:
    return _at(add_business_days(roll_forward(base), load.randrange(4)), CLAIM_TIME)


def _surrender_loaded(event_date: date, load: random.Random) -> datetime:
    return _claim(event_date, load)


def _death_loaded(event_date: date, load: random.Random) -> datetime:
    lag = claim_lag_months(load.random())
    base = event_date + timedelta(days=round(lag * params.CLAIM_LAG_SPEED * _DAYS_PER_MONTH))
    return _claim(base, load)


# --- 시뮬레이션 ---

def _business_day_in(start: date, end: date, u: float) -> date:
    days = [start + timedelta(n) for n in range((end - start).days)]
    days = [d for d in days if is_business_day(d)]
    return days[int(u * len(days))] if days else roll_forward(start)


def _reinstatement_date(lapse_on: date, maturity: date, rng: random.Random) -> date | None:
    """부활일 또는 None. 결정·날짜 난수 두 개를 실효마다 꺼낸다."""
    u_decide, u_date = rng.random(), rng.random()
    lo = add_months(lapse_on, 1)
    hi = add_months(lapse_on, params.REINSTATE_MAX_MONTHS)
    on = lo + timedelta(days=int(u_date * ((hi - lo).days + 1)))
    if u_decide >= params.REINSTATE_RATE or on > params.WINDOW_END or on >= maturity:
        return None
    return on


def _history(p: Policy, variant: str, seed: str) -> list[_Raw]:
    """관찰 기간과 상관없이 계약의 모든 사건을 시간순으로 만든다."""
    sim = random.Random(f"{seed}:sim")
    reinst = random.Random(f"{seed}:reinst")
    load = random.Random(f"{seed}:load")
    issue, prem = p.issue_date, p.monthly_premium_krw
    maturity = p.maturity_date
    pays_off = p.pay_months < p.term_months     # 납입완료 사건이 있는 계약
    raw = [_Raw(issue, "issue", _batch(issue))]
    status = "active"       # active | grace(실효 결정, 실효일 전) | lapsed(실효, 부활일 전)
    missed_k = lapse_on = reinstate_on = None
    paid_up = False
    k, start = 1, issue
    while start <= params.WINDOW_END:
        end = due_date(issue, k + 1)
        u_death, u_term, u_type, u_date, u_acc = (sim.random() for _ in range(5))
        if k == p.term_months + 1:          # start == maturity. 유예 중이면 실효보다 만기가 먼저
            raw.append(_Raw(start, "maturity", _batch(start)))
            break
        if status == "grace" and lapse_on < end:
            raw.append(_Raw(lapse_on, "lapse", _batch(lapse_on)))
            reinstate_on = _reinstatement_date(lapse_on, maturity, reinst)
            if reinstate_on is None:
                break
            status = "lapsed"
        if status == "lapsed" and reinstate_on < end:
            dues = sum(1 for j in range(missed_k, p.pay_months + 1)
                       if due_date(issue, j) <= reinstate_on)
            raw.append(_Raw(reinstate_on, "reinstatement", _batch(reinstate_on),
                            txns=(("arrears_premium", dues * prem),)))
            if pays_off and k >= p.pay_months:     # 미납분으로 마지막 기일까지 냈다
                on = max(reinstate_on, due_date(issue, p.pay_months) + timedelta(1))
                raw.append(_Raw(on, "paid_up", _batch(on)))
                paid_up = True
            status = "active"
            k, start = k + 1, end           # 부활한 달은 결정 없이 넘긴다
            continue
        if status != "active":
            k, start = k + 1, end
            continue

        month = []
        if k <= p.pay_months:
            month.append(_Raw(start, "premium", _batch(start), txns=(("premium", prem),)))
        if pays_off and k == p.pay_months:
            on = start + timedelta(1)
            month.append(_Raw(on, "paid_up", _batch(on)))
        if u_death < monthly_death_prob(p, k, start):
            on = start + timedelta(days=int(u_date * (end - start).days))
            accident = u_acc < params.ACCIDENT_SHARE
            txns = (("death_benefit", p.sum_insured_krw),)
            if accident and p.rider_sum_insured_krw > 0:
                txns += (("adb_benefit", p.rider_sum_insured_krw),)
            month.append(_Raw(on, "death", _death_loaded(on, load),
                              "accident" if accident else "disease", txns))
        elif u_term < monthly_lapse_prob(p, k, start, variant):
            if k < p.pay_months and u_type < params.LAPSE_SHARE:
                status, missed_k = "grace", k + 1
                lapse_on = lapse_date(end)
            else:
                on = _business_day_in(start, end, u_date)
                month.append(_Raw(on, "surrender", _surrender_loaded(on, load)))
        month.sort(key=lambda r: r.key)
        ended = False
        for r in month:
            if r.event_type == "paid_up":
                paid_up = True
            elif r.event_type == "surrender" and not paid_up:
                r = r._replace(txns=(("surrender_value", 0),))
            raw.append(r)
            if r.event_type in _EXITS:
                ended = True
                break
        if ended:
            break
        k, start = k + 1, end
    return raw


def _alive_on(raw: list[_Raw], day: date) -> bool:
    alive = False
    for r in sorted(raw, key=lambda r: r.key):
        if r.event_date > day:
            break
        if r.event_type in ("issue", "reinstatement"):
            alive = True
        elif r.event_type in _EXITS:
            alive = False
    return alive


def simulate(policy: Policy, seed: str, variant: str) -> SimResult:
    if variant not in VARIANTS:
        raise ValueError(f"variant는 {VARIANTS} 가운데 하나다: {variant!r}")
    raw = _history(policy, variant, seed)
    kept = sorted((r for r in raw
                   if r.event_type == "issue"
                   or (params.WINDOW_START <= r.event_date <= params.WINDOW_END
                       and r.loaded_at <= params.EXTRACT_AT)),
                  key=lambda r: r.key)
    events, txns = [], []
    for seq, r in enumerate(kept, start=1):
        event_id = f"{policy.policy_id}-{seq:04d}"
        events.append(Event(event_id, policy.policy_id, r.event_type, r.event_date,
                            r.loaded_at, r.cause))
        txns += [Txn(event_id, item, amount) for item, amount in r.txns]
    alive = _alive_on(raw, params.WINDOW_START - timedelta(1))
    return SimResult(alive, events, txns)
