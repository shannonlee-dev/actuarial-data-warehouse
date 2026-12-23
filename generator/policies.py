"""계약 속성 표본 추출. 계약 한 건의 속성만 만들고 사건은 simulate가 만든다."""
import random
from functools import lru_cache
from dataclasses import dataclass
from datetime import date, timedelta

from generator import params
from generator.calendar import add_months
from generator.pricing import main_premium as _main_premium, rider_premium

main_premium = lru_cache(maxsize=None)(_main_premium)  # 인자 조합이 유한해 캐시가 잘 맞는다


def _anniversary(b: date, year: int) -> date:
    """b의 year년 기념일. 2/29생은 평년에 3/1로 본다."""
    try:
        return b.replace(year=year)
    except ValueError:
        return date(year, 3, 1)


def completed_age(birth: date, on: date) -> int:
    return on.year - birth.year - (on < _anniversary(birth, on.year))


def _pricing_basis(issue: date) -> str:
    if issue >= date(2024, 4, 1):
        return "KIDI10"
    if issue >= date(2019, 4, 1):
        return "KIDI9"
    return "KIDI8"


def _choice(rng: random.Random, mix: dict):
    return rng.choices(list(mix), list(mix.values()))[0]


def _birth_date(rng: random.Random, issue: date, age: int) -> date:
    """completed_age(b, issue) == age 인 b 전체에서 균등 추출."""
    def clamp(y):
        return _anniversary(issue, y) if issue.month != 2 or issue.day != 29 else \
            (date(y, 2, 29) if y % 4 == 0 and (y % 100 or y % 400 == 0) else date(y, 2, 28))
    hi = clamp(issue.year - age)
    while completed_age(hi, issue) < age:
        hi -= timedelta(days=1)
    while completed_age(hi + timedelta(days=1), issue) >= age:
        hi += timedelta(days=1)
    lo = hi
    while completed_age(lo - timedelta(days=1), issue) == age:
        lo -= timedelta(days=1)
    return lo + timedelta(days=rng.randrange((hi - lo).days + 1))


@dataclass(frozen=True)
class Policy:
    policy_id: str
    product_id: str
    group_id: str
    issue_date: date
    birth_date: date
    entry_age: int
    sex: str
    term_months: int
    pay_months: int
    sum_insured_krw: int
    risk_class: str
    channel: str
    payment_method: str
    pricing_basis: str
    rider_sum_insured_krw: int
    main_premium_krw: int
    rider_premium_krw: int

    @property
    def monthly_premium_krw(self) -> int:
        return self.main_premium_krw + self.rider_premium_krw

    @property
    def maturity_date(self) -> date:
        return add_months(self.issue_date, self.term_months)

    @property
    def last_due_month(self) -> int:
        return self.pay_months


def sample_policy(rng: random.Random, policy_id: str, issue_date: date) -> Policy:
    sex = _choice(rng, params.SEX_MIX)
    while True:
        age = round(rng.gauss(params.ENTRY_AGE_MEAN, params.ENTRY_AGE_SD))
        if params.ENTRY_AGE_MIN <= age <= params.ENTRY_AGE_MAX:
            break
    while True:
        term = _choice(rng, params.TERM_MIX)
        term_months = 120 if term == "10Y" else (int(term[2:]) - age) * 12
        if term_months >= params.MIN_TERM_YEARS * 12:
            break
    if term == "10Y":
        pay_months = term_months
    else:
        while True:
            pay = _choice(rng, params.PAY_MIX)
            pay_months = {"10Y": 120, "20Y": 240, "FULL": term_months}[pay]
            if pay_months <= term_months:
                break
    si = _choice(rng, params.SUM_INSURED_MIX)
    risk = _choice(rng, params.RISK_MIX)
    channel = _choice(rng, params.CHANNEL_MIX)
    method = _choice(rng, params.PAYMENT_MIX)
    rider_si = min(si, params.RIDER_SI_CAP) if rng.random() < params.RIDER_RATE else 0
    birth = _birth_date(rng, issue_date, age)
    return Policy(
        policy_id=policy_id, product_id="TERM01", group_id=f"TERM01-{issue_date.year}",
        issue_date=issue_date, birth_date=birth, entry_age=age, sex=sex,
        term_months=term_months, pay_months=pay_months, sum_insured_krw=si,
        risk_class=risk, channel=channel, payment_method=method,
        pricing_basis=_pricing_basis(issue_date), rider_sum_insured_krw=rider_si,
        main_premium_krw=main_premium(sex, age, term_months // 12, pay_months // 12, si, risk),
        rider_premium_krw=rider_premium(rider_si) if rider_si else 0)
