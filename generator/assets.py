"""자산 500건, 회계 재무상태표, K-ICS 가용자본 계정.

회사 전체의 축소 모형이며 정기보험 계약과는 무관하다. 금액은 원 단위 정수다.
단순화: 두 평가일에 같은 자산(듀레이션 포함)을 두고, K-ICS 기본자본은 회계 자본 줄을 그대로 쓴다.
"""
import random
from dataclasses import dataclass
from datetime import timedelta
from fractions import Fraction

from generator import params

FOREIGN = "foreign_bond"


@dataclass
class AssetData:
    assets: list
    balance_sheet: list
    capital_accounts: list


def _exact(x: float) -> Fraction:
    """params의 소수를 적힌 값 그대로의 분수로 바꾼다."""
    return Fraction(str(x))


def _split(rng: random.Random, total: int, count: int) -> list:
    """total을 로그정규 가중치로 나눈다. 원 단위 차이는 마지막 종목에 둔다."""
    weights = [rng.lognormvariate(0, params.ASSET_AMOUNT_SIGMA) for _ in range(count)]
    scale = total / sum(weights)
    amounts = [int(w * scale) for w in weights[:-1]]
    return amounts + [total - sum(amounts)]


def _fill(assets: list, key: str, mix: dict, allowed=lambda asset, value: True, fixed=()):
    """금액 기준 비중이 mix에 가깝도록, 앞에서부터 가장 모자란 값을 붙인다. fixed는 이미 정해진 종목."""
    total = sum(a["book_value_krw"] for a in (*fixed, *assets))
    deficit = {value: share * total for value, share in mix.items()}
    for a in fixed:
        deficit[a[key]] -= a["book_value_krw"]
    for a in assets:
        a[key] = max((v for v in deficit if allowed(a, v)), key=deficit.get)
        deficit[a[key]] -= a["book_value_krw"]


def _term(rng: random.Random, asset_type: str):
    """(만기일, 수정 듀레이션). 만기가 없는 종류는 빈 문자열."""
    mix = params.BOND_TENOR_MIX.get(asset_type)
    if mix is None:
        return "", ""
    tenor = rng.choices(list(mix), list(mix.values()))[0]
    days = int(tenor * (1 - params.TENOR_JITTER * rng.random()) * 365)
    y = params.BOND_YIELD
    duration = (1 - (1 + y) ** (-days / 365)) / y  # 액면채의 수정 듀레이션
    return (params.VALUATION_DATES[-1] + timedelta(days=days)).isoformat(), round(duration, 2)


def _portfolio(rng: random.Random) -> list:
    """평가일과 무관한 종목 속성."""
    assets = []
    for asset_type, (pct, count) in params.ASSET_MIX.items():
        for amount in _split(rng, params.INVESTED_ASSETS * pct // 100, count):
            maturity, duration = _term(rng, asset_type)
            assets.append({"asset_id": f"A{len(assets) + 1:04d}", "asset_type": asset_type,
                           "currency": "KRW", "rating": "", "hedged": 0,
                           "maturity_date": maturity, "duration": duration, "book_value_krw": amount})

    def of(*types):
        # 큰 종목부터 배정해야 금액 비중이 목표에 가깝다
        return sorted((a for a in assets if a["asset_type"] in types),
                      key=lambda a: -a["book_value_krw"])

    ktb = of("ktb")
    for a in ktb:
        a["rating"] = "risk_free"
    # 특수채를 먼저 채워야 회사채가 쓸 수 없는 무위험 몫이 남지 않는다
    _fill(of("special_muni_bond") + of("corporate_bond"), "rating", params.RATING_MIX_DOMESTIC,
          allowed=lambda a, r: not (a["asset_type"] == "corporate_bond" and r == "risk_free"),
          fixed=ktb)
    foreign = of(FOREIGN)
    _fill(foreign, "rating", params.RATING_MIX_FOREIGN)
    _fill(foreign, "currency", params.CURRENCY_MIX)
    _fill(foreign, "hedged", {1: params.HEDGE_RATIO, 0: 1 - params.HEDGE_RATIO})
    return assets


def _fair_value(asset: dict, rate_change: Fraction) -> int:
    """듀레이션이 있는 종목(채권·대출)만 금리 변화에 따라 움직인다."""
    if asset["duration"] == "":
        return asset["book_value_krw"]
    return round(asset["book_value_krw"] * (1 - _exact(asset["duration"]) * rate_change))


def build_assets(seed: int) -> AssetData:
    portfolio = _portfolio(random.Random(seed))
    q1, q2 = (d.isoformat() for d in params.VALUATION_DATES)
    changes = {q1: Fraction(0), q2: _exact(params.RATE_CHANGE_Q2)}
    assets = [{"asset_id": a["asset_id"], "as_of_date_val": d,
               **{k: v for k, v in a.items() if k != "asset_id"},
               "fair_value_krw": _fair_value(a, change)}
              for d, change in changes.items() for a in portfolio]

    fair = {d: sum(a["fair_value_krw"] for a in assets if a["as_of_date_val"] == d) for d in changes}
    oci = {d: fair[d] - params.INVESTED_ASSETS for d in changes}
    liabilities = round(params.TOTAL_ASSETS * _exact(params.LIABILITY_RATIO))
    retained = params.TOTAL_ASSETS - liabilities - params.CAPITAL_STOCK
    equity = {d: (("capital_stock", "자본금", params.CAPITAL_STOCK),
                  ("retained_earnings", "이익잉여금", retained),
                  ("accumulated_oci", "기타포괄손익누계액", oci[d])) for d in changes}

    # 후순위채: 두 평가일 평균 (기본자본 - 공제)에 대해 보완자본 비중이 목표가 되는 금액
    share = _exact(params.SUPPLEMENTARY_SHARE)
    mean_basic = Fraction(sum(sum(v for *_, v in equity[d]) - params.INTANGIBLE_ASSETS
                              for d in changes), len(changes))
    sub_debt = round(share / (1 - share) * mean_basic)

    balance_sheet, capital_accounts = [], []
    for d in changes:
        lines = [("invested_assets", "운용자산", "asset", fair[d]),
                 ("non_invested_assets", "비운용자산", "asset",
                  params.TOTAL_ASSETS - params.INVESTED_ASSETS),
                 ("insurance_liabilities", "보험부채", "liability",
                  liabilities - sub_debt - params.OTHER_LIABILITIES),
                 ("subordinated_debt", "후순위채", "liability", sub_debt),
                 ("other_liabilities", "기타부채", "liability", params.OTHER_LIABILITIES),
                 *((i, n, "equity", v) for i, n, v in equity[d])]
        balance_sheet += [{"as_of_date_val": d, "line_id": i, "line_name": n, "side": s,
                           "amount_krw": v} for i, n, s, v in lines]
        accounts = [*((i, n, v, "basic", 0) for i, n, v in equity[d]),
                    ("intangible_assets", "무형자산", params.INTANGIBLE_ASSETS, "basic", 1),
                    ("subordinated_debt", "후순위채", sub_debt, "supplementary", 0)]
        capital_accounts += [{"as_of_date_val": d, "account_id": i, "account_name": n,
                              "amount_krw": v, "capital_class": c, "deduction": x}
                             for i, n, v, c, x in accounts]
    return AssetData(assets, balance_sheet, capital_accounts)
