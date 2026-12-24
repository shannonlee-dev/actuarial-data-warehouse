"""생성 데이터를 목표값·공개 통계와 나란히 놓은 비교표를 만든다.

    python3 compare.py          # results/comparison.md를 쓴다

1. 커밋된 CSV(data/full1000-control, data/full1000-shifted, data/assets)를 읽는다. 다시 생성하지
   않는다.
2. 표본 잡음이 있는 항목은 구간으로 판정한다. 이런 행이 m개이면 행마다 신뢰수준 1 - 0.05/m을
   쓴다(본페로니 조정). 그래야 m개를 모두 볼 때 우연히 하나라도 FAIL이 될 확률이 5% 이하다.
   조정하지 않은 95% 구간도 함께 보인다.
3. 평균 나이, 보험료 기준점, 자산 비중은 미리 정한 허용 범위로 판정한다.
"""
import csv
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import NamedTuple

from generator import params
from generator.calendar import add_months, due_date, lapse_date
from generator.policies import Policy
from generator.pricing import main_premium
from generator.simulate import monthly_death_prob, monthly_lapse_prob

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
OUT = ROOT / "results" / "comparison.md"
FAMILY_CONFIDENCE = 0.95
AGE_TOLERANCE_SE, PREMIUM_TOLERANCE, WEIGHT_TOLERANCE = 2, 0.10, 0.001
DASH = "—"

# 문서 끝에 모아 싣는 출처. 모두 조사 보고서에 있는 링크다.
REPORT = "../research/reports/정기보험%20합성%20데이터%20공개%20통계.md"
LINKS = {
    "조사 보고서": REPORT,
    "이투데이": "https://www.etoday.co.kr/news/view/2449620",
    "디지털타임스": "https://www.dt.co.kr/article/11426570",
    "KIRI 2022-13": "https://www.kiri.or.kr/pdf/%EC%97%B0%EA%B5%AC%EC%9E%90%EB%A3%8C/%EC%97%B0%EA%B5%AC%EB%B3%B4%EA%B3%A0%EC%84%9C/nre2022-13_4.pdf",
    "금감원 2023": "https://eiec.kdi.re.kr/policy/materialView.do?num=250641",
    "금감원 2025": "https://eiec.kdi.re.kr/policy/materialView.do?num=280360",
    "CEO스코어데일리 2025-01": "https://m.ceoscoredaily.com/page/view/2025011315261841918",
    "CEO스코어데일리 2026-06": "https://ceoscoredaily.com/page/view/2026062210583385490",
    "헤럴드경제": "https://biz.heraldcorp.com/article/10722966",
    "한화 e정기 상품요약서": "https://direct.hanwhalife.com/products/downloadProxy/%ED%95%9C%ED%99%94%EC%83%9D%EB%AA%85%20e%EC%A0%95%EA%B8%B0%EB%B3%B4%ED%97%98%20%EB%AC%B4%EB%B0%B0%EB%8B%B9_%EC%83%81%ED%92%88%EC%9A%94%EC%95%BD%EC%84%9C_20260105.pdf?docUrl=dynamic%2Fdirect%2Fproduct%2Fcms_BIKjIaMJiTdjM9ri_1767660113946.pdf",
    "파이낸셜뉴스 2025-11-18": "https://www.fnnews.com/news/202511181839268420",
}


# --- 구간 ---

def _quantile(pmf, q: float) -> int:
    """누적확률이 q 이상이 되는 가장 작은 정수."""
    cdf = 0.0
    for x, p in enumerate(pmf):
        cdf += p
        if cdf >= q:
            return x
    return x


def binomial_interval(n: int, p: float, confidence: float = 0.95) -> tuple[float, float]:
    """비율의 구간. 정규근사를 쓰고, n·p가 5 미만이면 정확 이항 분위수를 쓴다."""
    tail = (1 - confidence) / 2
    if n * p < 5:
        pmf = [math.comb(n, x) * p ** x * (1 - p) ** (n - x) for x in range(n + 1)]
        return _quantile(pmf, tail) / n, _quantile(pmf, 1 - tail) / n
    half = NormalDist().inv_cdf(1 - tail) * math.sqrt(p * (1 - p) / n)
    return p - half, p + half


def poisson_interval(mu: float, confidence: float = 0.95) -> tuple[int, int]:
    """건수의 구간(정확 포아송 분위수)."""
    tail = (1 - confidence) / 2

    def pmf():
        p = math.exp(-mu)
        for x in range(int(mu + 20 * math.sqrt(mu) + 50)):
            yield p
            p *= mu / (x + 1)
    return _quantile(pmf(), tail), _quantile(pmf(), 1 - tail)


# --- 표의 행 ---

@dataclass(frozen=True)
class CompareRow:
    item: str
    generated: str
    expected: str
    public_reference: str
    basis_note: str
    verdict: str                    # PASS | FAIL | 비교불가
    section: str = ""
    interval_95: str = DASH         # 조정하지 않은 95% 구간
    verdict_interval: str = DASH    # 판정에 쓴 구간 또는 허용 범위
    outside_95: bool | None = None  # 구간으로 판정한 행만 참·거짓, 나머지는 None


class _Share(NamedTuple):
    """이항 구간으로 판정할 비율: 표본 n건 가운데 hits건, 기대 비율 p."""
    section: str
    item: str
    hits: int
    n: int
    p: float
    public: str
    note: str
    extra: str = ""     # 생성 결과 칸에 덧붙일 참고값

    def judge(self, confidence: float) -> CompareRow:
        value = self.hits / self.n
        plain = binomial_interval(self.n, self.p)
        adjusted = binomial_interval(self.n, self.p, confidence)
        return CompareRow(
            self.item, f"{value:.1%} ({self.hits}/{self.n}){self.extra}", f"{self.p:.1%}",
            self.public, self.note, _verdict(adjusted[0] <= value <= adjusted[1]), self.section,
            *(f"{max(lo, 0):.1%} ~ {min(hi, 1):.1%}" for lo, hi in (plain, adjusted)),
            not plain[0] <= value <= plain[1])


class _Count(NamedTuple):
    """포아송 구간으로 판정할 건수."""
    section: str
    item: str
    count: int
    mu: float
    public: str
    note: str

    def judge(self, confidence: float) -> CompareRow:
        plain, adjusted = poisson_interval(self.mu), poisson_interval(self.mu, confidence)
        return CompareRow(
            self.item, f"{self.count}건", f"{self.mu:.2f}건", self.public, self.note,
            _verdict(adjusted[0] <= self.count <= adjusted[1]), self.section,
            f"{plain[0]} ~ {plain[1]}건", f"{adjusted[0]} ~ {adjusted[1]}건",
            not plain[0] <= self.count <= plain[1])


def _verdict(ok: bool) -> str:
    return "PASS" if ok else "FAIL"


# --- 원천 읽기 ---

class Contract(NamedTuple):
    policy: Policy
    paid: frozenset     # premium 사건이 있는 날짜(= 납입기일)
    events: list        # premium을 뺀 [(event_type, event_date)] (날짜 순)


def _read(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def load_contracts(folder: Path) -> list[Contract]:
    covers = defaultdict(dict)
    for r in _read(folder / "coverages.csv"):
        covers[r["policy_id"]][r["coverage_id"]] = (int(r["sum_insured_krw"]),
                                                   int(r["monthly_premium_krw"]))
    paid, events = defaultdict(set), defaultdict(list)
    for r in _read(folder / "events.csv"):
        on = date.fromisoformat(r["event_date"])
        if r["event_type"] == "premium":
            paid[r["policy_id"]].add(on)
        else:
            events[r["policy_id"]].append((r["event_type"], on))
    out = []
    for r in _read(folder / "contracts.csv"):
        pid = r["policy_id"]
        rider = covers[pid].get("ADB", (0, 0))
        out.append(Contract(
            Policy(pid, r["product_id"], r["group_id"], date.fromisoformat(r["issue_date"]),
                   date.fromisoformat(r["birth_date"]), int(r["entry_age"]), r["sex"],
                   int(r["term_months"]), int(r["pay_months"]), int(r["sum_insured_krw"]),
                   r["risk_class"], r["channel"], r["payment_method"], r["pricing_basis"],
                   rider[0], covers[pid]["MAIN"][1], rider[1]),
            frozenset(paid[pid]), sorted(events[pid], key=lambda e: e[1])))
    return out


# --- 계약별 계산 ---

def _month_index(issue: date, day: date) -> int:
    """day가 속한 달력 달의 납입기일이 몇 회차인지."""
    return (day.year - issue.year) * 12 + day.month - issue.month + 1


def decision_month(policy: Policy, event_type: str, event_date: date) -> int:
    """종료가 결정된 회차 k. 시뮬레이터가 해지 확률을 적용한 달이다.

    실효일은 미납 기일이 속한 달의 두 달 뒤 1일이고, 미납 기일은 k+1회차다. 그래서 두 달을
    되돌려 미납 회차를 찾고 1을 뺀다. 해약은 해약일이 들어 있는 회차다.
    """
    if event_type == "lapse":
        return _month_index(policy.issue_date, add_months(event_date, -2)) - 1
    k = _month_index(policy.issue_date, event_date)
    return k if due_date(policy.issue_date, k) <= event_date else k - 1


def persists(c: Contract, k: int) -> bool:
    """1..k회차 보험료를 모두 납입기일에 냈는가. 실효 후 부활한 계약은 아니라고 본다."""
    return all(due_date(c.policy.issue_date, j) in c.paid for j in range(1, k + 1))


def expected_persistency(p: Policy, k: int) -> float:
    """k회차 보험료까지 낼 모형 확률. 1..k-1회차 달에 사망도 해지도 없어야 한다."""
    prob = 1.0
    for j in range(1, k):
        start = due_date(p.issue_date, j)
        prob *= ((1 - monthly_death_prob(p, j, start))
                 * (1 - monthly_lapse_prob(p, j, start, "control")))
    return prob


def exposed_months(c: Contract):
    """시뮬레이터가 사망을 판정한 달을 (k, 그 달에서 관찰 기간에 든 날짜 비율)로 준다.

    k회차 달은 [기일(k), 기일(k+1))이다. 시뮬레이터의 규칙을 관측된 사건만으로 되짚는다.

    - 납입 기간: 그 달 보험료를 냈으면 노출이다. 보험료를 못 낸 유예 기간, 실효 기간, 부활한
      달에는 시뮬레이터가 사망을 판정하지 않으므로 노출에서 뺀다.
    - 납입 후: 납입완료 다음 회차부터 종료 사건이 있는 달까지 노출이다.
    - 달 중간에 사망·해약해도 그 달 전체를 노출로 센다. 판정은 달이 시작할 때 한 번 하고,
      사망 판정이 해지보다 먼저이기 때문이다.
    - 관찰 시작·끝에 걸친 달: 사망일은 그 달 안에서 균등하게 정해지므로, 관찰 기간에 든 날짜
      비율만큼만 센다. 관찰 시작에 걸친 달의 보험료는 데이터에 없다. 이때는 실효일에서
      미납 기일을 되짚어, 이미 유예 중이던 계약만 뺀다. 바로 그 달에 부활한 계약은 부활
      사건이 관찰 전이라 데이터로 알 수 없어 노출로 센다(있어도 한 달 치라 영향이 없다).
    """
    p, first, last = c.policy, params.WINDOW_START, params.WINDOW_END
    final_exits = [d for t, d in c.events if t in ("surrender", "death", "maturity")]
    paid_up = next((d for t, d in c.events if t == "paid_up"), None)
    k = max(1, _month_index(p.issue_date, first) - 1)
    while k <= p.term_months and (start := due_date(p.issue_date, k)) <= last:
        end = due_date(p.issue_date, k + 1)
        if end <= first:
            exposed = False
        elif k > p.pay_months:
            exposed = (paid_up is not None and paid_up < start
                       and not any(d < start for d in final_exits))
        elif start >= first:
            exposed = start in c.paid
        else:
            lapse = next((d for t, d in c.events if t == "lapse"), None)
            exposed = lapse is None or decision_month(p, "lapse", lapse) >= k
        if exposed:
            inside = (min(end, last + timedelta(1)) - max(start, first)).days
            yield k, inside / (end - start).days
        k += 1


# --- 항목별 행 ---

ATTR, PERSIST, DEATH, PREMIUM, ASSET, SHIFTED = (
    "계약 속성", "유지율", "사망 건수", "보험료 기준점", "자산 종류 비중", "변화 표본")
_CHANNELS = {"GA": "GA(독립 판매대리점)", "captive": "전속 설계사", "TM": "TM(전화 판매)",
             "CM": "CM(온라인)", "bank_other": "방카·기타"}
_CHANNEL_PUBLIC = {"GA": "44.3%", "captive": "25.7%", "TM": "14.2%(홈쇼핑 포함)", "CM": "2.3%"}


def _attribute_specs(contracts: list[Contract]) -> list[_Share]:
    everyone = [c.policy for c in contracts]
    new = [p for p in everyone if p.issue_date >= params.WINDOW_START]

    def spec(item, test, p, public, note):
        total = sum(map(test, everyone))
        return _Share(ATTR, item, sum(map(test, new)), len(new), p, public, note,
                      f" · 전체 {len(everyone):,}건은 {total / len(everyone):.1%}")

    specs = [spec("성별 — 남", lambda p: p.sex == "M", params.SEX_MIX["M"],
                  "정기보험 성별 통계 없음", "목표는 가정이다. 여자는 나머지라 따로 판정하지 않는다")]
    for name, share in params.CHANNEL_MIX.items():
        known = _CHANNEL_PUBLIC.get(name)
        specs.append(spec(
            f"채널 — {_CHANNELS[name]}", lambda p, name=name: p.channel == name, share,
            f"생보 전체 신계약 {known} ([이투데이])" if known else DASH,
            "정기보험은 온라인 판매가 많다고 보고 공개값보다 높게 가정했다" if name == "CM"
            else "목표는 생보 전체 통계를 참고한 가정이다"))
    for amount, share in params.SUM_INSURED_MIX.items():
        label = f"{amount // 100_000_000}억" if amount >= 100_000_000 else f"{amount // 10_000:,}만"
        specs.append(spec(f"가입금액 — {label}원",
                          lambda p, amount=amount: p.sum_insured_krw == amount, share,
                          "분포 통계 없음", "목표는 가정이다"))
    specs.append(spec("특약 부가율 — 재해사망특약", lambda p: p.rider_sum_insured_krw > 0,
                      params.RIDER_RATE, "공개 통계 없음", "목표는 가정이다"))
    return specs


def _mean_age_row(contracts: list[Contract]) -> CompareRow:
    ages = [c.policy.entry_age for c in contracts]
    new = [c.policy.entry_age for c in contracts if c.policy.issue_date >= params.WINDOW_START]
    mean, target = sum(new) / len(new), params.ENTRY_AGE_MEAN
    tolerance = AGE_TOLERANCE_SE * params.ENTRY_AGE_SD / math.sqrt(len(new))
    return CompareRow(
        "평균 가입나이", f"{mean:.2f}세 · 전체 {len(ages):,}건은 {sum(ages) / len(ages):.2f}세",
        f"{target}세", "생보 전체 가입자 46.0세(2019년, [디지털타임스])",
        f"표준오차 = 표준편차 {params.ENTRY_AGE_SD}세 ÷ √{len(new)}. 공개값은 신규 가입이 아니라 "
        "전체 가입자의 나이라서 참고만 한다",
        _verdict(abs(mean - target) <= tolerance), ATTR,
        verdict_interval=f"{target - tolerance:.2f} ~ {target + tolerance:.2f}세"
                         f"(±{AGE_TOLERANCE_SE}×표준오차)")


# (이름, 가입일 시작, 끝, 회차별 공시값). 공시는 측정연도 기준이라 13회차는 판매 다음 해,
# 25회차는 판매 다다음 해의 값을 붙인다. 2024년 25회차는 조사 보고서 표에 66.6~69.2로 묶여
# 있지만, 조사 노트를 보면 69.2는 생보가 아니라 생손보 전체 값이라 생보 값 66.6만 쓴다.
_NONE = "조사 보고서에 해당 측정연도 값 없음"
COHORTS = (
    ("2020년 하반기", date(2020, 7, 1), date(2020, 12, 31),
     {13: "생보 보장성 83.7%(2021년, [KIRI 2022-13])",
      25: "생보 70.0%(2022년, [CEO스코어데일리 2025-01])"}),
    ("2021년", date(2021, 1, 1), date(2021, 12, 31),
     {13: _NONE, 25: "생보 60.7%(2023년, [CEO스코어데일리 2025-01])"}),
    ("2022년", date(2022, 1, 1), date(2022, 12, 31),
     {13: "생손보 84.4%(2023년, [금감원 2023])",
      25: "생보 66.6%(2024년, [CEO스코어데일리 2026-06])"}),
    ("2023년", date(2023, 1, 1), date(2023, 12, 31),
     {13: _NONE, 25: "생보 76.0~76.2%(2025년, [헤럴드경제], [CEO스코어데일리 2026-06])"}),
    ("2024년", date(2024, 1, 1), date(2024, 12, 31),
     {13: "생손보 87.9%(2025년, [금감원 2025])", 25: _NONE}),
)


def _persistency_specs(contracts: list[Contract]) -> list:
    """코호트·회차마다 _Share, 관찰할 수 있는 계약이 없으면 비교불가 행."""
    out = []
    for k in (13, 25):
        for name, first, last, public in COHORTS:
            cohort = [c for c in contracts if first <= c.policy.issue_date <= last]
            seen = [c for c in cohort if due_date(c.policy.issue_date, k) <= params.WINDOW_END]
            item = f"{k}회차 유지율 — {name} 판매"
            if not seen:
                out.append(CompareRow(
                    item, "관찰 가능한 계약 0건", DASH, public[k],
                    f"사유: {k}회차 납입기일이 모두 관찰 종료일({params.WINDOW_END}) 뒤다",
                    "비교불가", PERSIST))
                continue
            note = "계약별 월 사망·해지 확률로 계산한 기대값과 비교한다"
            if len(seen) < len(cohort):
                note += (f". {len(cohort)}건 가운데 {k}회차 기일이 관찰 종료일까지 온 "
                         f"{len(seen)}건만 센다")
            out.append(_Share(PERSIST, item, sum(persists(c, k) for c in seen), len(seen),
                              sum(expected_persistency(c.policy, k) for c in seen) / len(seen),
                              public[k], note))
    return out


def _death_spec(contracts: list[Contract]) -> _Count:
    mu = sum(monthly_death_prob(c.policy, k, due_date(c.policy.issue_date, k)) * inside
             for c in contracts for k, inside in exposed_months(c))
    deaths = sum(t == "death" for c in contracts for t, _ in c.events)
    return _Count(DEATH, "사망 건수 — 5년, 전체 1,000건", deaths, mu,
                  "공개 통계 없음. [조사 보고서]의 계산으로는 1~4건",
                  "계약이 실제로 노출된 달의 월 사망확률을 더한 값이 기대 건수다")


def _premium_rows() -> list[CompareRow]:
    rows = []
    for (sex, age), anchor in params.PREMIUM_ANCHORS.items():
        years = 60 - age
        got = main_premium(sex, age, years, years, 100_000_000, "standard")
        rows.append(CompareRow(
            f"월보험료 — {'남' if sex == 'M' else '여'} {age}세", f"{got:,}원", f"{anchor:,}원",
            f"{anchor:,}원([한화 e정기 상품요약서])",
            f"1억원·60세만기·전기납·표준체. 차이 {got / anchor - 1:+.1%}",
            _verdict(abs(got - anchor) <= PREMIUM_TOLERANCE * anchor), PREMIUM,
            verdict_interval=f"{anchor * (1 - PREMIUM_TOLERANCE):,.0f} ~ "
                             f"{anchor * (1 + PREMIUM_TOLERANCE):,.0f}원(±{PREMIUM_TOLERANCE:.0%})"))
    return rows


_BONDS = "채권 전체 약 51%"
_LOANS = "대출채권 전체 14%"
_REST = "현금·부동산 등 나머지 약 4%"
_ASSETS = {     # 종류: (이름, 업계 구성, 판정 근거에 덧붙일 말)
    "ktb": ("국고채", _BONDS, "국고채·특수채·회사채 목표의 합이 51%다"),
    "special_muni_bond": ("특수채·지방채", _BONDS, "국고채·특수채·회사채 목표의 합이 51%다"),
    "corporate_bond": ("국내 회사채", _BONDS, "국고채·특수채·회사채 목표의 합이 51%다"),
    "foreign_bond": ("해외채권", "외화증권 13%", "공개값은 외화 주식 등도 포함할 수 있다"),
    "beneficiary_fund": ("수익증권·대체투자", "수익증권 13%", "업계 비중을 그대로 썼다"),
    "equity": ("주식", "주식 5%", "업계 비중에 가깝게 정했다"),
    "policy_loan": ("약관대출", _LOANS, "대출 세 종류 목표의 합은 15%다"),
    "mortgage_pf_loan": ("부동산담보·PF 대출", _LOANS, "대출 세 종류 목표의 합은 15%다"),
    "corporate_loan": ("기업대출", _LOANS, "대출 세 종류 목표의 합은 15%다"),
    "real_estate": ("부동산", _REST, "부동산·현금·기타 목표의 합은 5%다"),
    "cash": ("현금", _REST, "부동산·현금·기타 목표의 합은 5%다"),
    "other": ("기타", _REST, "부동산·현금·기타 목표의 합은 5%다"),
}


def _asset_rows() -> list[CompareRow]:
    book = Counter()
    for r in _read(DATA / "assets" / "assets.csv"):
        book[r["as_of_date_val"], r["asset_type"]] += int(r["book_value_krw"])
    days = [d.isoformat() for d in params.VALUATION_DATES]
    totals = {d: sum(v for (on, _), v in book.items() if on == d) for d in days}
    tolerance = WEIGHT_TOLERANCE * 100      # %p
    rows = []
    for kind, (pct, _) in params.ASSET_MIX.items():
        name, public, note = _ASSETS[kind]
        shares = [book[d, kind] / totals[d] for d in days]
        ok = all(abs(s - pct / 100) <= WEIGHT_TOLERANCE + 1e-12 for s in shares)
        rows.append(CompareRow(
            f"자산 — {name}", " / ".join(f"{s:.2%}" for s in shares), f"{pct}%",
            f"{public} ([파이낸셜뉴스 2025-11-18])", f"장부가 기준. {note}", _verdict(ok), ASSET,
            verdict_interval=f"{pct - tolerance:.1f} ~ {pct + tolerance:.1f}%"
                             f"(±{tolerance:.1f}%p)"))
    return rows


# --- 변화 표본 ---

SHIFT_YEARS = (("2023-07~2024-06", date(2023, 7, 1), date(2024, 6, 30)),
               ("2024-07~2025-06", date(2024, 7, 1), date(2025, 6, 30)))
SHIFT_CELLS = tuple((group, year) for group in ("GA", "그 밖") for year, *_ in SHIFT_YEARS)


def _shift_cell(p: Policy, k: int):
    """13~24회차이고 기일이 변화 기간 안이면 (채널 구분, 기일 연도), 아니면 None."""
    if not params.SHIFT_MONTHS[0] <= k <= params.SHIFT_MONTHS[1]:
        return None
    due = due_date(p.issue_date, k)
    group = "GA" if p.channel == "GA" else "그 밖"
    return next(((group, name) for name, lo, hi in SHIFT_YEARS if lo <= due <= hi), None)


def shift_counts(contracts: list[Contract]) -> Counter:
    """종료가 결정된 회차로 센 실효·해약 수. 데이터에 사건으로 남은 것만 센다."""
    out = Counter()
    for c in contracts:
        for kind, on in c.events:
            if kind in ("lapse", "surrender"):
                cell = _shift_cell(c.policy, decision_month(c.policy, kind, on))
                if cell:
                    out[cell] += 1
    return out


def _recorded_share(p: Policy, k: int) -> float:
    """k회차에 결정된 해지가 관찰 종료일까지 사건으로 남을 비율.

    실효일은 결정보다 한 달 넘게 뒤라서 마지막 석 달의 결정은 실효 사건이 아직 없다.
    """
    start, end = due_date(p.issue_date, k), due_date(p.issue_date, k + 1)
    lapse = params.LAPSE_SHARE * (lapse_date(end) <= params.WINDOW_END)
    inside = (min(end, params.WINDOW_END + timedelta(1)) - start).days / (end - start).days
    return lapse + (1 - params.LAPSE_SHARE) * inside


def shift_expectation(control: list[Contract]):
    """변화 배수가 뜻하는 평균 종료 수.

    계약마다 변화 구간에서 처음 노출된 달의 실제 상태(두 표본이 같다)에서 출발해, 두 변형의
    월 확률로 이후 종료 수의 기대값을 계산한다. 부활 뒤의 두 번째 종료는 드물어 뺀다.

    (대조 칸별 평균, 변화 칸별 평균, 증가분 표준편차, 대조 합계 표준편차)를 준다.
    """
    means = {v: Counter() for v in ("control", "shifted")}
    var_extra = var_control = 0.0
    for c in control:
        p = c.policy
        months = [k for k in range(params.SHIFT_MONTHS[0], params.SHIFT_MONTHS[1] + 1)
                  if _shift_cell(p, k)]
        first = next((k for k in months if due_date(p.issue_date, k) in c.paid), None)
        if first is None:
            continue
        total = {}
        for variant, mean in means.items():
            alive, total[variant] = 1.0, 0.0
            for k in range(first, months[-1] + 1):
                start = due_date(p.issue_date, k)
                alive *= 1 - monthly_death_prob(p, k, start)
                lapse = monthly_lapse_prob(p, k, start, variant)
                recorded = alive * lapse * _recorded_share(p, k)
                mean[_shift_cell(p, k)] += recorded
                total[variant] += recorded
                alive *= 1 - lapse
        # 두 표본은 난수가 같아 계약마다 증가분이 0 아니면 1이다(베르누이).
        extra = total["shifted"] - total["control"]
        var_extra += extra * (1 - extra)
        var_control += total["control"] * (1 - total["control"])
    return means["control"], means["shifted"], math.sqrt(var_extra), math.sqrt(var_control)


def _shift_rows(control: list[Contract], shifted: list[Contract]) -> list[CompareRow]:
    got = shift_counts(control), shift_counts(shifted)
    want = shift_expectation(control)

    def row(label, cells, note):
        a, b = (sum(c[x] for x in cells) for c in got)
        ea, eb = (sum(m[x] for x in cells) for m in want[:2])
        return CompareRow(
            f"13~24회차 종료 수 — {label}", f"대조 {a}건 → 변화 {b}건 ({b - a:+d})",
            f"대조 {ea:.1f}건 → 변화 {eb:.1f}건 ({eb - ea:+.1f})", DASH,
            f"사유: 정보 표시. {note}", "비교불가", SHIFTED)

    mult = {"GA": params.SHIFT[2]["GA"], "그 밖": params.SHIFT[2]["other"]}
    rows = [row(f"{'GA' if group == 'GA' else 'GA 밖의 채널'}, 기일 {year}", [(group, year)],
                f"변화 표본의 월 해지율은 대조의 {mult[group]}배다") for group, year in SHIFT_CELLS]
    a, b = (sum(c.values()) for c in got)
    extra = sum(want[1].values()) - sum(want[0].values())
    rows.append(row("합계", SHIFT_CELLS,
                    f"실제 증가는 {b - a:+d}건, 배수가 뜻하는 평균 증가는 {extra:+.1f}건"
                    f"(표준편차 {want[2]:.1f}건)이다. 대조 표본의 종료 수도 우연만으로 표준편차 "
                    f"{want[3]:.1f}건만큼 흔들린다"))
    return rows


# --- 표 만들기 ---

def build_rows() -> list[CompareRow]:
    control = load_contracts(DATA / "full1000-control")
    shifted = load_contracts(DATA / "full1000-shifted")
    pending = [*_attribute_specs(control), _mean_age_row(control), *_persistency_specs(control),
               _death_spec(control), *_premium_rows(), *_asset_rows(),
               *_shift_rows(control, shifted)]
    judged = sum(not isinstance(r, CompareRow) for r in pending)
    confidence = 1 - (1 - FAMILY_CONFIDENCE) / judged
    return [r if isinstance(r, CompareRow) else r.judge(confidence) for r in pending]


# 절마다 표 아래에 싣는 설명
NOTES = {
    ATTR: (
        "관찰 기간(2020-07-01~2025-06-30)에 가입한 550건으로 판정한다. 나머지 450건은 2020-07-01까지 "
        "살아남은 계약만 골라 넣은 것이라, 해지가 적은 채널과 최근 가입 계약이 더 많이 남아 있을 수 "
        "있고 목표 비중에서 그대로 뽑은 표본이 아니다. 그래서 전체 1,000건의 값은 참고로만 보인다.",
        "목표가 가정이므로 PASS는 \"생성기가 정한 대로 뽑았다\"는 뜻이다. 실제 정기보험 가입자의 "
        "구성과 같다는 뜻이 아니다.",
        "95% 구간을 벗어난 행이 많은 까닭이 생성기의 치우침인지 따로 점검했다. 이 문단의 숫자는 "
        "`compare.py`가 계산한 값이 아니라 2026-12-24에 한 번 실행해 얻은 값이다. 시드 0~19,999마다 "
        "같은 방법으로 550건을 뽑아 위 12행을 세었더니, 4행 이상 벗어난 시드는 77개(약 0.4%)였다. "
        "12행의 평균 비율은 모두 목표와 0.03%p 안에서 같았다. 생성기가 치우친 것이 아니라, 이 "
        "데이터의 시드(13000)가 드물게 나오는 표본이라는 뜻이다.",
    ),
    PERSIST: (
        "k회차 유지율은 1회차부터 k회차까지 모든 보험료를 납입기일에 낸 계약의 비율이다. 그 전에 "
        "사망한 계약과 실효했다가 부활한 계약은 유지로 세지 않는다. 대조 표본에서 k회차 기일이 관찰 종료일까지 온 계약만 "
        "센다.",
        "기대값은 생성기가 쓰는 월 사망·해지 확률로 계산했다. 그래서 PASS는 \"생성기가 정한 확률대로 "
        "나왔다\"는 뜻이고, 실제 정기보험의 유지율과 같다는 뜻이 아니다. 생성기의 판매연도 배수를 공시 "
        "유지율에 맞춰 정했으므로, 생성 결과나 기대값이 공시와 가까운 것은 일부 그렇게 만든 결과이고 "
        "독립된 검증이 아니다.",
        "금감원 등의 공시 유지율은 판정에 쓰지 않는다. 정의가 다르기 때문이다. 금감원 공시는 "
        "계약금액 기준(유지계약액 ÷ 신계약액)이고 이 표는 건수 기준이다. 공시는 정기보험만이 아니라 업계 전체(또는 생보 전체, 생보 "
        "보장성)의 값이다. 사망한 계약과 실효 후 부활한 계약을 다루는 방식도 다를 수 있다.",
        "공시는 측정한 해의 값이다. 13회차에는 판매 다음 해, 25회차에는 판매 다다음 해의 공시를 "
        "나란히 놓았다.",
    ),
    DEATH: (
        "보험료를 낸 달과 납입완료 뒤 유지 중인 달을 노출로 센다. 미납 유예 기간, 실효 기간, 부활한 "
        "달은 생성기가 사망을 판정하지 않으므로 뺀다. 관찰 시작과 끝에 걸친 달은 관찰 기간에 든 "
        "날짜 비율만큼만 센다.",
        "기대 건수는 생성기가 쓰는 월 사망확률로 계산했다. 그래서 PASS는 \"생성기가 정한 확률대로 "
        "나왔다\"는 뜻이고, 실제 정기보험의 사망률과 같다는 뜻이 아니다.",
        "데이터에는 추출일(2025-08-31)까지 보고된 사망만 있다. 아직 보고되지 않은 사망만큼 기대 "
        "건수가 조금 크게 잡히지만 보정하지 않았다.",
        "사망이 몇 건뿐이라 이 데이터로 사망률을 분석할 수는 없다. 사망·늦은 보고·재마감 사례는 손으로 "
        "만든 고정 표본 20건에 있다.",
    ),
    PREMIUM: (
        "생성기의 부가 배수(순보험료에 사업비 등을 얹는 배수)는 성별마다 이 기준점 세 개의 평균으로 "
        "정했다. 그래서 평균 수준이 맞는 것은 당연하고, 이 표는 나이에 따라 오르는 모양이 맞는지를 "
        "본다. 독립된 검증은 아니다.",
    ),
    ASSET: (
        "생성 결과는 두 평가일(2025-03-31 / 2025-06-30)의 비중이다. 비중은 장부가로 잰다. 공정가는 "
        "금리에 따라 움직여 비중도 조금 달라진다.",
        "자산은 회사 전체를 줄인 모형이고 이 정기보험 1,000건을 받치는 자산이 아니다. 금액을 목표에 "
        "맞춰 나누었으므로 PASS는 합계가 맞는다는 확인이다.",
    ),
    SHIFTED: (
        "변화 표본은 대조 표본과 계약과 난수가 같고, 2023-07-01~2025-06-30에 13~24회차인 계약의 월 "
        "해지율만 높다. 실효와 해약을 종료가 결정된 회차(실효는 마지막으로 보험료를 낸 회차)로 "
        "세었다. 목표·기대값 칸은 배수가 뜻하는 평균이다.",
        "2025년 4~6월에 결정된 실효는 실효일이 관찰 종료일 뒤라서 데이터에 사건이 없고, 이 표에도 "
        "없다. 기대값도 같은 기준으로 계산했다.",
        "**이 표본에서 실제로 늘어난 종료 수는 배수가 뜻하는 평균 증가보다 작다.** 평균 증가만큼 "
        "나타났더라도 우연한 흔들림에 견주어 뚜렷하게 크지 않으므로, 이 한 쌍의 1,000건만으로는 "
        "변화를 찾아내지 못할 수 있다. 결과를 보고 시드를 바꾸면 "
        "원하는 신호를 고르는 셈이므로 그대로 둔다. 확실히 찾아내려면 계약 수를 늘려야 한다.",
    ),
}
_HEADER = ("항목", "생성 결과", "목표·기대값", "95% 구간", "판정 구간", "공개 참고값", "판정 근거",
           "판정")


def _chance(m: int, k: int) -> float:
    """독립인 m행 가운데 k행 이상이 95% 구간을 벗어날 확률."""
    return sum(math.comb(m, x) * 0.05 ** x * 0.95 ** (m - x) for x in range(k, m + 1))


def _summary(rows: list[CompareRow]) -> list[str]:
    counts = Counter(r.verdict for r in rows)
    judged = [r for r in rows if r.outside_95 is not None]
    outside = [r.item for r in judged if r.outside_95]
    m = len(judged)
    chance = 1 - 0.95 ** m
    lines = [
        f"전체 {len(rows)}행: PASS {counts['PASS']} · FAIL {counts['FAIL']} · "
        f"비교불가 {counts['비교불가']}",
        f"구간으로 판정한 행은 {m}개다. 그 가운데 95% 구간을 벗어난 행은 {len(outside)}개"
        + (f"({', '.join(outside)})" if outside else "")
        + f"이고, 생성기가 정확해도 우연히 벗어날 것으로 기대되는 행은 약 {m * 0.05:.1f}개"
          f"({m} × 5%)다.",
        f"{m}개를 95% 구간으로만 판정하면 생성기가 정확해도 하나 이상 FAIL이 될 확률이 약 "
        f"{chance:.0%}다(행끼리 독립일 때). 그래서 판정 구간은 행마다 신뢰수준을 "
        f"{1 - 0.05 / m:.2%}로 높였다(본페로니 조정). 이 규칙은 결과를 보기 전에 정했다.",
    ]
    if len(outside) > m * 0.05:
        attrs = [r for r in judged if r.section == ATTR]
        attrs_outside = sum(r.outside_95 for r in attrs)
        lines.insert(2, (
            f"95% 구간을 벗어난 {len(outside)}개는 기대보다 많다. 행끼리 독립이라고 단순하게 보면 "
            f"{len(outside)}개 이상 벗어날 확률은 약 {_chance(m, len(outside)):.1%}다. 벗어난 행 가운데 "
            f"{attrs_outside}개가 계약 속성 {len(attrs)}행에 있고, 이 {len(attrs)}행만 보면 그럴 확률은 "
            f"약 {_chance(len(attrs), attrs_outside):.1%}라서 드물게 나오는 표본이다. 판정 "
            "규칙으로는 FAIL이 아니지만 위 항목은 목표와 차이가 큰 편이라고 알고 써야 한다. 결과를 "
            "보고 시드나 매개변수를 바꾸지는 않았다."))
    return lines


def write_markdown(rows: list[CompareRow], path: Path) -> None:
    lines = [
        "# 생성 데이터와 공개 통계 비교표", "",
        "1,000건은 표본이 작아 구간 판정을 한다. 생성 결과가 목표와 똑같은지가 아니라, 우연히 생길 수 "
        "있는 차이 안에 있는지를 본다.", "",
        "`python3 compare.py`가 커밋된 데이터(`data/full1000-control`, `data/full1000-shifted`, "
        "`data/assets`)로 만든다. 공개 참고값과 그 한계는 [조사 보고서]에 있다.", "",
        "- **PASS / FAIL** — 생성 결과가 판정 구간 안에 있다 / 밖에 있다.",
        "- **비교불가** — 판정하지 않는다. 사유를 판정 근거에 적었다.",
        "- **95% 구간** — 목표대로 뽑았을 때 100번 중 95번쯤 들어올 범위다. 참고로 보인다.",
        "- **판정 구간** — 여러 행을 한꺼번에 보는 점을 고려해 넓힌 구간, 또는 미리 정한 허용 범위다.",
        "- **공개 참고값** — 나란히 볼 공개 통계다. 보험료 기준점 말고는 판정에 쓰지 않는다.", "",
        "## 요약", ""]
    lines += [f"- {s}" for s in _summary(rows)]
    for section in dict.fromkeys(r.section for r in rows):
        lines += ["", f"## {section}", "", "| " + " | ".join(_HEADER) + " |",
                  "|" + "---|" * len(_HEADER)]
        for r in rows:
            if r.section == section:
                lines.append("| " + " | ".join(
                    (r.item, r.generated, r.expected, r.interval_95, r.verdict_interval,
                     r.public_reference, r.basis_note, r.verdict)) + " |")
        for note in NOTES.get(section, ()):
            lines += ["", note]
    lines += ["", *(f"[{name}]: {url}" for name, url in LINKS.items())]
    # "13~24"처럼 물결표가 두 번 나오는 줄이 취소선으로 그려지지 않게 한다.
    text = "\n".join(x if x.startswith("[") else x.replace("~", "\\~") for x in lines) + "\n"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8", newline="\n")


def main() -> None:
    rows = build_rows()
    write_markdown(rows, OUT)
    counts = Counter(r.verdict for r in rows)
    print(f"비교 {len(rows)}행 → {OUT}")
    print("  ".join(f"{v} {counts[v]}" for v in ("PASS", "FAIL", "비교불가")))


if __name__ == "__main__":
    main()
