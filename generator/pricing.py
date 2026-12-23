"""가격용 사망률, 순보험료, 부가 배수, 월보험료."""
from functools import lru_cache

from generator import params
from generator.lifetable import qx


@lru_cache(maxsize=None)
def _mult(sex: str, age: int) -> float:
    pts = sorted((a, q) for (s, a), q in params.PRICING_ANCHORS_QX.items() if s == sex)
    ratios = [(a, q / qx(params.PRICING_BASE_YEAR, sex, a)) for a, q in pts]
    if age <= ratios[0][0]:
        return ratios[0][1]
    if age >= ratios[-1][0]:
        return ratios[-1][1]
    for (a0, r0), (a1, r1) in zip(ratios, ratios[1:]):
        if a0 <= age <= a1:
            return r0 + (r1 - r0) * (age - a0) / (a1 - a0)
    raise AssertionError("unreachable")


def pricing_qx(sex: str, age: int) -> float:
    return qx(params.PRICING_BASE_YEAR, sex, age) * _mult(sex, age)


def net_annual_premium(sex, entry_age, term_years, pay_years, sum_insured) -> float:
    """연 단위: 보험금 연말 지급, 보험료 연초 납입. SI x A1(x:n) / a-due(x:m)."""
    v = 1 / (1 + params.INTEREST)
    tp = 1.0
    a1 = 0.0
    adue = 0.0
    for t in range(term_years):
        if t < pay_years:
            adue += v ** t * tp
        q = pricing_qx(sex, entry_age + t)
        a1 += v ** (t + 1) * tp * q
        tp *= 1 - q
    return sum_insured * a1 / adue


@lru_cache(maxsize=None)
def loading(sex: str) -> float:
    """세 기준점(1억·60세만기·전기납·표준체)에서 anchor/(순보험료/12)의 평균."""
    vals = []
    for (s, age), want in params.PREMIUM_ANCHORS.items():
        if s == sex:
            n = 60 - age
            vals.append(want / (net_annual_premium(sex, age, n, n, 100_000_000) / 12))
    return sum(vals) / len(vals)


def main_premium(sex, entry_age, term_years, pay_years, sum_insured, risk_class) -> int:
    d = params.PREFERRED_DISCOUNT[sex] if risk_class == "preferred" else 0.0
    net = net_annual_premium(sex, entry_age, term_years, pay_years, sum_insured)
    return int(round(net / 12 * loading(sex) * (1 - d), -1))


def rider_premium(rider_sum_insured: int) -> int:
    return int(round(params.RIDER_PREMIUM_PER_100M * rider_sum_insured / 100_000_000, -1))
