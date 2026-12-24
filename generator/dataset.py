"""데이터셋 조립과 CSV 쓰기.

1. 후보마다 키(`pre:{j}`·`new:{j}`)가 있고, `f"{seed}:{key}"`가 판매일·속성·사건 난수를 정한다.
2. 관찰 전 후보는 control 시뮬레이션으로 관찰 시작에 살아 있는 것만 받는다. 그래서 두 변형의
   계약이 같다.
3. 받은 계약을 `(issue_date, key)` 순으로 정렬해 ID를 주고, 그 ID로 다시 시뮬레이션한다.
4. 모든 파일은 행 키 순으로 쓴다. 원천 4개는 계약을 하나씩 만들면서 바로 쓴다. 행 키가 모두
   계약 번호로 시작하므로, 계약 번호 순으로 받아 계약 안에서만 정렬하면 전체가 키 순이다.
"""
import csv
import random
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from closing.load import CLOSE_COLUMNS, META, SOURCES
from generator import params
from generator.assets import AssetData
from generator.calendar import add_business_days, standard_closes
from generator.policies import sample_policy
from generator.simulate import simulate

# 마감하는 평가일: 기초(2024년 말)와 자산을 평가하는 두 분기 말
AS_OF_DATES = (date(2024, 12, 31), *params.VALUATION_DATES)
_COLUMNS = {s.table: s.columns for s in SOURCES}
# 자산 파일: (이름, source_system, 정렬 키)
_ASSET_FILES = (("assets", "ALM", ("as_of_date_val", "asset_id")),
                ("balance_sheet", "GL", ("as_of_date_val", "line_id")),
                ("capital_accounts", "GL", ("as_of_date_val", "account_id")))


@dataclass
class Dataset:
    policies: list      # [Policy] (policy_id 순)
    events: list        # [Event]
    txns: list          # [Txn]


def _candidate(seed: int, key: str, first: date, last: date):
    """후보 하나. 판매일은 [first, last]에서 균등하게 뽑는다."""
    rng = random.Random(f"{seed}:{key}")
    issue = first + timedelta(days=rng.randrange((last - first).days + 1))
    return sample_policy(rng, key, issue)


def iter_dataset(n_pre: int, n_new: int, seed: int, variant: str):
    """계약 번호 순으로 `(Policy, [Event], [Txn])`를 하나씩 내준다."""
    accepted = []       # [(key, Policy)]
    j = 0
    while len(accepted) < n_pre:
        key = f"pre:{j}"
        policy = _candidate(seed, key, params.PRODUCT_LAUNCH,
                            params.WINDOW_START - timedelta(days=1))
        if simulate(policy, f"{seed}:{key}", "control").alive_at_window_start:
            accepted.append((key, policy))
        j += 1
    for j in range(n_new):
        key = f"new:{j}"
        accepted.append((key, _candidate(seed, key, params.WINDOW_START, params.WINDOW_END)))
    accepted.sort(key=lambda c: (c[1].issue_date, c[0]))

    for i, (key, policy) in enumerate(accepted, start=1):
        policy = replace(policy, policy_id=f"{i:012d}")
        result = simulate(policy, f"{seed}:{key}", variant)
        yield policy, result.events, result.txns


def build_dataset(n_pre: int, n_new: int, seed: int, variant: str) -> Dataset:
    """`iter_dataset`을 메모리에 모두 모은다. 큰 표본에는 쓰지 않는다."""
    ds = Dataset([], [], [])
    for policy, events, txns in iter_dataset(n_pre, n_new, seed, variant):
        ds.policies.append(policy)
        ds.events += events
        ds.txns += txns
    return ds


def _by_policy(ds: Dataset):
    """모아 둔 Dataset을 `iter_dataset`과 같은 모양으로 내준다.

    계약이 없는 사건이나 사건이 없는 거래가 있으면 조용히 버리지 않고 멈춘다.
    """
    events, txns = defaultdict(list), defaultdict(list)
    policy_of = {}
    for e in ds.events:
        events[e.policy_id].append(e)
        policy_of[e.event_id] = e.policy_id
    left = events.keys() - {p.policy_id for p in ds.policies}
    if left:
        raise ValueError(f"Dataset에 없는 계약의 사건이 있다: {', '.join(sorted(left))}")
    for t in ds.txns:
        if t.event_id not in policy_of:
            raise ValueError(f"Dataset에 없는 사건의 거래가 있다: {t.event_id}")
        txns[policy_of[t.event_id]].append(t)
    for p in sorted(ds.policies, key=lambda p: p.policy_id):
        yield p, events[p.policy_id], txns[p.policy_id]


def _meta(loaded_at: datetime, source_system: str, data_version: str) -> dict:
    """META 열. 업무일과 적재 배치는 적재 시각의 날짜에서 만든다."""
    day = loaded_at.date()
    return {"as_of_date": day.isoformat(), "source_system": source_system,
            "load_batch_id": f"{source_system}-{day:%Y%m%d}",
            "created_at": loaded_at.isoformat(), "data_version": data_version}


def _write(path: Path, header, rows, key) -> None:
    """rows(dict)를 key 순으로 쓴다. 없는 값(None)은 빈 문자열이 된다."""
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, header, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda r: tuple(r[k] for k in key)))


def _closes(data_version: str) -> list:
    rows = []
    for as_of in AS_OF_DATES:
        for kind, day in zip(("initial", "reclose"), standard_closes(as_of)):
            cutoff = datetime.combine(day, params.CLOSE_TIME, tzinfo=params.KST)
            rows.append({"close_id": f"{as_of.isoformat()}-{kind}",
                         "as_of_date": as_of.isoformat(), "close_type": kind,
                         "cutoff_at": cutoff.isoformat(), "data_version": data_version,
                         "observation_start": params.WINDOW_START.isoformat()})
    return rows


def _policy_rows(policy, events, txns, data_version: str) -> dict:
    """계약 하나의 원천 행: 테이블 → [dict]. 계약·담보의 적재 시각은 issue 사건의 것이다."""
    event_meta = {e.event_id: _meta(e.loaded_at, "PAS", data_version) for e in events}
    meta = {e.event_type: event_meta[e.event_id] for e in events}["issue"]
    coverages = [("MAIN", policy.sum_insured_krw, policy.main_premium_krw)]
    if policy.rider_sum_insured_krw > 0:
        coverages.append(("ADB", policy.rider_sum_insured_krw, policy.rider_premium_krw))
    return {
        "contracts": [{**{c: getattr(policy, c) for c in _COLUMNS["contracts"]}, **meta}],
        "coverages": [{"policy_id": policy.policy_id, "coverage_id": coverage_id,
                       "sum_insured_krw": sum_insured, "monthly_premium_krw": premium, **meta}
                      for coverage_id, sum_insured, premium in coverages],
        "events": [{**{c: getattr(e, c) for c in _COLUMNS["events"]},
                    "loaded_at": e.loaded_at.isoformat(), **event_meta[e.event_id]}
                   for e in events],
        "transactions": [{**{c: getattr(t, c) for c in _COLUMNS["transactions"]},
                          **event_meta[t.event_id]} for t in txns]}


def write_dataset(ds, out_dir: Path, data_version: str) -> None:
    """원천 4개 CSV와 closes.csv를 쓴다. ds는 `Dataset`이나 `iter_dataset`의 결과다.

    전에 쓴 closes.csv를 먼저 지우고 맨 나중에 새로 쓴다. 쓰다가 멈춘 폴더는 closes.csv가
    없어서 마감할 수 없다.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "closes.csv").unlink(missing_ok=True)
    with ExitStack() as files:
        writers = {}
        for source in SOURCES:
            f = files.enter_context(open(out_dir / f"{source.table}.csv", "w", encoding="utf-8",
                                         newline=""))
            writers[source] = csv.DictWriter(f, source.columns + META, lineterminator="\n")
            writers[source].writeheader()
        for policy, events, txns in _by_policy(ds) if isinstance(ds, Dataset) else ds:
            rows = _policy_rows(policy, events, txns, data_version)
            for source, writer in writers.items():
                writer.writerows(sorted(rows[source.table],
                                        key=lambda r: tuple(r[k] for k in source.key)))
    _write(out_dir / "closes.csv", CLOSE_COLUMNS, _closes(data_version),
           ("as_of_date", "cutoff_at"))


def write_assets(data: AssetData, out_dir: Path, data_version: str) -> None:
    """자산 3개 CSV를 쓴다. 평가일 다음 영업일 일 배치에 적재한 것으로 본다."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, source_system, key in _ASSET_FILES:
        rows = []
        for row in getattr(data, name):
            day = add_business_days(date.fromisoformat(row["as_of_date_val"]), 1)
            loaded_at = datetime.combine(day, params.BATCH_TIME, tzinfo=params.KST)
            rows.append({**row, **_meta(loaded_at, source_system, data_version)})
        _write(out_dir / f"{name}.csv", tuple(rows[0]), rows, key)
