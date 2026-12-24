"""평가일 스냅샷, 사건 재생 증감, 재마감 차이, 마감 실행과 결과 쓰기.

1. 스냅샷은 `sql/status.sql`로 만든다. 한 번 만든 마감본은 `close_snapshots`에 저장하고
   다시 계산하지 않는다(덮어쓰지 않는다). 임시 DB라서 한 번의 실행 안에서만 그렇다.
2. 증감은 직전 같은 종류 마감본(기초)에서 출발한다. 기초 이후 적재된 직전 평가일 이전
   사건은 전기 정정으로 따로 보이고, 그 밖의 증감은 Python으로 사건을 계약별로 재생해
   센다. 재생은 `status.sql`을 쓰지 않으므로, 기초 + 증감 = 기말이 SQL과 Python의 대사다.
3. 재마감 차이는 같은 평가일의 1차 마감본과 재마감본을 계약 단위로 비교하고, 그 차이를
   만든 늦은 적재 사건의 ID를 붙인다.
"""
import csv
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import NamedTuple, Sequence

from closing.load import KST, SOURCES, InputError, connect, load

ROOT = Path(__file__).resolve().parent.parent
STATUS_SQL = ROOT / "sql" / "status.sql"

MOVEMENTS = ("opening", "prior_correction", "new", "reinstatement", "surrender", "lapse",
             "death", "maturity", "paid_up", "closing")
EXITS = ("surrender", "lapse", "death", "maturity")
# 같은 날 사건의 적용 순서. status.sql의 CASE와 같은 순서다.
SAME_DAY_ORDER = ("issue", "premium", "paid_up", "reinstatement", "lapse", "surrender",
                  "death", "maturity")
_RANK = {t: i for i, t in enumerate(SAME_DAY_ORDER)}

SNAPSHOT_COLUMNS = ("policy_id", "in_force", "paying", "monthly_premium_krw")
SUMMARY_COLUMNS = ("close_id", "as_of_date", "close_type", "cutoff_at", "status", "source_rows",
                   "passed_rows", "quarantined_rows", "in_force", "paying", "paying_premium_krw")
ROLLFORWARD_COLUMNS = ("close_id", "movement", "count", "premium_krw")
RECLOSE_COLUMNS = ("as_of_date", "policy_id", "initial_in_force", "reclose_in_force",
                   "initial_premium", "reclose_premium", "cause_event_ids")
QUARANTINE_COLUMNS = ("source_table", "row_key", "load_batch_id", "loaded_at", "rule", "reason",
                      "raw_json")
CONTRACT_ATTRIBUTES = ("issue_date", "birth_date", "sex", "entry_age", "channel",
                       "pricing_basis", "monthly_premium_krw")
HANDOFF_COLUMNS = (("event_id", "policy_id", "event_type", "event_date", "loaded_at", "cause")
                   + CONTRACT_ATTRIBUTES + ("observation_start", "observation_end", "data_version"))


class Close(NamedTuple):
    close_id: str
    as_of_date: date
    close_type: str         # initial | reclose
    cutoff_at: datetime
    data_version: str
    observation_start: date


class StatusRow(NamedTuple):
    policy_id: str
    in_force: bool
    paying: bool
    monthly_premium_krw: int    # 납입 중일 때 계약 보험료, 아니면 0


@dataclass
class CloseRun:
    dataset: str
    closes: list                # [Close] (평가일, 마감 시각 순)
    snapshots: dict             # close_id → [StatusRow]
    summary: list               # [dict] SUMMARY_COLUMNS
    rollforwards: dict          # close_id → {movement: (건수, 보험료)}
    reclose_diffs: dict         # 재마감 close_id → reclose_diff 행
    quarantine: list            # [tuple] QUARANTINE_COLUMNS
    handoff: list               # [tuple] HANDOFF_COLUMNS


def _timestamp(moment: datetime) -> str:
    """원천과 같은 `YYYY-MM-DDTHH:MM:SS+09:00` 문자열. 문자열 비교가 시각 비교가 되게 한다."""
    if moment.tzinfo is None:
        raise ValueError(f"시간대가 없는 시각은 비교할 수 없다: {moment}")
    return moment.astimezone(KST).isoformat(timespec="seconds")


def closes(db) -> list[Close]:
    rows = db.execute(
        "SELECT close_id, as_of_date, close_type, cutoff_at, data_version, observation_start"
        " FROM closes ORDER BY as_of_date, cutoff_at, close_id").fetchall()
    return [Close(cid, date.fromisoformat(as_of), kind, datetime.fromisoformat(cutoff), version,
                  date.fromisoformat(start))
            for cid, as_of, kind, cutoff, version, start in rows]


def snapshot(db, as_of: date, cutoff: datetime) -> list[StatusRow]:
    """평가일 as_of에 cutoff까지 적재된 사건으로 본 계약 상태. issue가 적용된 계약마다 1행."""
    rows = db.execute(STATUS_SQL.read_text(encoding="utf-8"),
                      {"as_of": as_of.isoformat(), "cutoff": _timestamp(cutoff)}).fetchall()
    return [StatusRow(pid, bool(in_force), bool(paying), premium)
            for pid, in_force, paying, premium in rows]


def stored_snapshot(db, close: Close) -> list[StatusRow]:
    """마감본. 처음 부를 때 만들어 저장하고, 그 뒤로는 저장된 것을 돌려준다."""
    db.execute("CREATE TABLE IF NOT EXISTS close_snapshots ("
               " close_id TEXT NOT NULL, policy_id TEXT NOT NULL, in_force INTEGER NOT NULL,"
               " paying INTEGER NOT NULL, monthly_premium_krw INTEGER NOT NULL,"
               " PRIMARY KEY (close_id, policy_id))")
    stored = db.execute("SELECT 1 FROM close_snapshots WHERE close_id = ? LIMIT 1",
                        (close.close_id,)).fetchone()
    if stored is None:
        rows = snapshot(db, close.as_of_date, close.cutoff_at)
        with db:
            db.executemany("INSERT INTO close_snapshots VALUES (?, ?, ?, ?, ?)",
                           [(close.close_id, *r) for r in rows])
    rows = db.execute("SELECT policy_id, in_force, paying, monthly_premium_krw"
                      " FROM close_snapshots WHERE close_id = ? ORDER BY policy_id",
                      (close.close_id,)).fetchall()
    return [StatusRow(pid, bool(in_force), bool(paying), premium)
            for pid, in_force, paying, premium in rows]


def _totals(rows: Sequence[StatusRow]) -> tuple[int, int]:
    """(유지 건수, 납입 중 월보험료 합)."""
    return sum(r.in_force for r in rows), sum(r.monthly_premium_krw for r in rows)


def _replay(db, prev: Close, close: Close) -> dict[str, tuple[int, int]]:
    """(prev.as_of, close.as_of] 사건을 계약별로 시간순 재생해 증감 항목을 센다.

    출발 상태는 snapshot(prev.as_of, close.cutoff)이다. 유출 항목은 양의 크기로 센다.
    보험료는 유출이면 직전에 납입 중이었을 때, 유입이면 납입 중이 될 때의 계약 보험료다.
    """
    cutoff = _timestamp(close.cutoff_at)
    prev_as_of = prev.as_of_date.isoformat()
    start = {r.policy_id: r for r in snapshot(db, prev.as_of_date, close.cutoff_at)}
    paid_up_before = {pid for (pid,) in db.execute(
        "SELECT DISTINCT policy_id FROM events WHERE event_type = 'paid_up'"
        " AND event_date <= ? AND loaded_at <= ?", (prev_as_of, cutoff))}
    events = db.execute(
        "SELECT e.policy_id, e.event_date, e.event_type, e.event_id, c.monthly_premium_krw"
        " FROM events AS e JOIN contracts AS c ON c.policy_id = e.policy_id"
        " WHERE e.event_date > ? AND e.event_date <= ? AND e.loaded_at <= ?",
        (prev_as_of, close.as_of_date.isoformat(), cutoff)).fetchall()
    events.sort(key=lambda e: (e[0], e[1], _RANK[e[2]], e[3]))

    moves = {m: [0, 0] for m in MOVEMENTS[2:-1]}
    state = {}      # policy_id → [issued, in_force, paid_up]

    def add(movement, count, premium):
        moves[movement][0] += count
        moves[movement][1] += premium

    for pid, _, kind, _, premium in events:
        if pid not in state:
            row = start.get(pid)
            state[pid] = [row is not None, row is not None and row.in_force,
                          pid in paid_up_before]
        s = state[pid]
        issued, in_force, paid_up = s
        paying = in_force and not paid_up
        if kind == "issue":
            if not issued:
                s[0] = s[1] = True
                add("new", 1, 0 if paid_up else premium)
        elif kind == "paid_up":
            if paying:
                add("paid_up", 0, premium)
            s[2] = True
        elif kind == "reinstatement":
            if issued and not in_force:
                s[1] = True
                add("reinstatement", 1, 0 if paid_up else premium)
        elif kind in EXITS:
            if in_force:
                s[1] = False
                add(kind, 1, premium if paying else 0)
    return {m: (c, p) for m, (c, p) in moves.items()}


def rollforward(db, prev_close: Close, close: Close) -> dict[str, tuple[int, int]]:
    """항목별 (건수, 납입 중 월보험료). 순서는 MOVEMENTS.

    opening + prior_correction + new + reinstatement − surrender − lapse − death − maturity
    = closing이고, 보험료는 여기에 − paid_up을 더한다.
    """
    if prev_close.as_of_date >= close.as_of_date:
        raise ValueError(f"{prev_close.close_id}는 {close.close_id}보다 앞선 평가일이 아니다")
    opening = _totals(stored_snapshot(db, prev_close))
    restated = _totals(snapshot(db, prev_close.as_of_date, close.cutoff_at))
    result = {"opening": opening,
              "prior_correction": (restated[0] - opening[0], restated[1] - opening[1]),
              **_replay(db, prev_close, close),
              "closing": _totals(stored_snapshot(db, close))}
    return {m: result[m] for m in MOVEMENTS}


def balance(rf: dict[str, tuple[int, int]]) -> tuple[int, int]:
    """증감 공식의 좌변 (건수, 보험료). closing과 같아야 한다."""
    inflow = ("opening", "prior_correction", "new", "reinstatement")
    count = sum(rf[m][0] for m in inflow) - sum(rf[m][0] for m in EXITS)
    premium = sum(rf[m][1] for m in inflow) - sum(rf[m][1] for m in EXITS + ("paid_up",))
    return count, premium


def reclose_diff(db, initial: Close, reclose: Close) -> list[tuple]:
    """같은 평가일의 1차 마감본과 재마감본이 다른 계약.

    행: (policy_id, initial_in_force, reclose_in_force, initial_premium, reclose_premium,
    cause_event_ids). 한쪽에 없는 계약은 유지 아님·보험료 0으로 본다. cause_event_ids는
    평가일 이전에 일어나 1차 마감 뒤, 재마감까지 적재된 그 계약 사건의 ID를 `;`로 잇는다.
    """
    if initial.as_of_date != reclose.as_of_date:
        raise ValueError(f"{initial.close_id}와 {reclose.close_id}의 평가일이 다르다")
    before = {r.policy_id: (r.in_force, r.monthly_premium_krw)
              for r in stored_snapshot(db, initial)}
    after = {r.policy_id: (r.in_force, r.monthly_premium_krw)
             for r in stored_snapshot(db, reclose)}
    late = db.execute(
        "SELECT policy_id, event_date, event_type, event_id FROM events"
        " WHERE event_date <= ? AND loaded_at > ? AND loaded_at <= ?",
        (initial.as_of_date.isoformat(), _timestamp(initial.cutoff_at),
         _timestamp(reclose.cutoff_at))).fetchall()
    late.sort(key=lambda e: (e[0], e[1], _RANK[e[2]], e[3]))
    causes = {}
    for pid, _, _, event_id in late:
        causes.setdefault(pid, []).append(event_id)
    rows = []
    for pid in sorted(before.keys() | after.keys()):
        a = before.get(pid, (False, 0))
        b = after.get(pid, (False, 0))
        if a != b:
            rows.append((pid, a[0], b[0], a[1], b[1], ";".join(causes.get(pid, ()))))
    return rows


def _row_counts(db, cutoff: str) -> tuple[int, int, int]:
    """cutoff까지 적재된 원천 4개 테이블의 (원천, 통과, 격리) 행 수.

    원천 = staging, 통과 = 통과 테이블 + 재전송 기록, 격리 = quarantine에서 따로 센다.
    """
    tables = tuple(s.table for s in SOURCES)
    marks = ", ".join("?" * len(tables))

    def count(sql, *args):
        return db.execute(sql, args).fetchone()[0]

    source = sum(count(f"SELECT COUNT(*) FROM stg_{s.table} WHERE {s.loaded_at} <= ?", cutoff)
                 for s in SOURCES)
    passed = sum(count(f"SELECT COUNT(*) FROM {s.table} WHERE {s.loaded_at} <= ?", cutoff)
                 for s in SOURCES)
    passed += count(f"SELECT COUNT(*) FROM resends WHERE loaded_at <= ?"
                    f" AND source_table IN ({marks})", cutoff, *tables)
    quarantined = count(f"SELECT COUNT(*) FROM quarantine WHERE loaded_at <= ?"
                        f" AND source_table IN ({marks})", cutoff, *tables)
    return source, passed, quarantined


def _check_timestamps(db) -> None:
    """적재 시각이 모두 +09:00 형식이어야 문자열 비교가 시각 비교다."""
    pattern = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+09:00"
    for s in SOURCES:
        bad = db.execute(f"SELECT COUNT(*) FROM {s.table} WHERE {s.loaded_at} NOT GLOB ?",
                         (pattern,)).fetchone()[0]
        if bad:
            raise InputError(f"{s.table}.{s.loaded_at}: 형식이 다른 적재 시각 {bad}행")


def _handoff(db, closes_: Sequence[Close]) -> list[tuple]:
    """마지막 재마감 cutoff까지 통과한 사건 전체와 계약 속성, 관찰 기간, 데이터 버전.

    관찰 종료일은 마감 목록의 마지막 평가일이다.
    """
    starts = {c.observation_start for c in closes_}
    if len(starts) != 1:
        raise InputError("closes.csv: observation_start가 하나가 아니다:"
                         f" {', '.join(sorted(map(str, starts)))}")
    recloses = [c for c in closes_ if c.close_type == "reclose"] or list(closes_)
    last = max(recloses, key=lambda c: c.cutoff_at)
    attributes = ", ".join(f"c.{a}" for a in CONTRACT_ATTRIBUTES)
    rows = db.execute(
        "SELECT e.event_id, e.policy_id, e.event_type, e.event_date, e.loaded_at,"
        f" COALESCE(e.cause, ''), {attributes}"
        " FROM events AS e JOIN contracts AS c ON c.policy_id = e.policy_id"
        " WHERE e.loaded_at <= ? ORDER BY e.event_id", (_timestamp(last.cutoff_at),)).fetchall()
    observation_end = max(c.as_of_date for c in closes_)
    tail = (last.observation_start.isoformat(), observation_end.isoformat(), last.data_version)
    return [tuple(r) + tail for r in rows]


def run_closes(dataset_dir: Path, extra_batches: Sequence[Path] = ()) -> CloseRun:
    """새 임시 DB에 적재하고 마감 목록의 모든 마감을 실행한다."""
    db = connect()
    try:
        load(db, Path(dataset_dir), [Path(b) for b in extra_batches])
        _check_timestamps(db)
        all_closes = closes(db)
        snapshots = {c.close_id: stored_snapshot(db, c) for c in all_closes}

        summary = []
        for c in all_closes:
            source, passed, quarantined = _row_counts(db, _timestamp(c.cutoff_at))
            in_force, premium = _totals(snapshots[c.close_id])
            summary.append({
                "close_id": c.close_id, "as_of_date": c.as_of_date.isoformat(),
                "close_type": c.close_type, "cutoff_at": _timestamp(c.cutoff_at),
                "status": "보류" if quarantined else "확정",
                "source_rows": source, "passed_rows": passed, "quarantined_rows": quarantined,
                "in_force": in_force, "paying": sum(r.paying for r in snapshots[c.close_id]),
                "paying_premium_krw": premium})

        rollforwards = {}
        for c in all_closes:
            earlier = [p for p in all_closes
                       if p.close_type == c.close_type and p.as_of_date < c.as_of_date]
            if not earlier:
                continue
            prev = max(earlier, key=lambda p: (p.as_of_date, p.cutoff_at))
            rf = rollforward(db, prev, c)
            if balance(rf) != rf["closing"]:
                raise ValueError(f"{c.close_id}: 증감 공식이 맞지 않는다 {balance(rf)} ≠"
                                 f" {rf['closing']} ({rf})")
            rollforwards[c.close_id] = rf

        reclose_diffs = {}
        for c in all_closes:
            if c.close_type != "reclose":
                continue
            initials = [p for p in all_closes
                        if p.close_type == "initial" and p.as_of_date == c.as_of_date]
            if len(initials) > 1:
                raise InputError(f"closes.csv: {c.as_of_date}의 1차 마감이 둘 이상이다")
            if initials:
                reclose_diffs[c.close_id] = reclose_diff(db, initials[0], c)

        quarantine = [tuple(r) for r in db.execute(
            f"SELECT {', '.join(QUARANTINE_COLUMNS)} FROM quarantine"
            " ORDER BY source_table, row_key, loaded_at, rule, quarantine_id")]
        return CloseRun(Path(dataset_dir).name, all_closes, snapshots, summary, rollforwards,
                        reclose_diffs, quarantine, _handoff(db, all_closes))
    finally:
        db.close()


def _write(path: Path, header: Sequence[str], rows) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _cell(value):
    return int(value) if isinstance(value, bool) else value


def write_results(run: CloseRun, out_dir: Path) -> None:
    """마감 결과 CSV를 out_dir에 쓴다. 이전 실행의 스냅샷 파일은 지운다."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("snapshot_*.csv"):
        old.unlink()
    _write(out_dir / "close_summary.csv", SUMMARY_COLUMNS,
           ([row[k] for k in SUMMARY_COLUMNS] for row in run.summary))
    _write(out_dir / "rollforward.csv", ROLLFORWARD_COLUMNS,
           ((close_id, m, *run.rollforwards[close_id][m])
            for close_id in sorted(run.rollforwards) for m in MOVEMENTS))
    by_id = {c.close_id: c for c in run.closes}
    _write(out_dir / "reclose_diff.csv", RECLOSE_COLUMNS,
           ((by_id[close_id].as_of_date.isoformat(), *map(_cell, row))
            for close_id in sorted(run.reclose_diffs) for row in run.reclose_diffs[close_id]))
    _write(out_dir / "quarantine.csv", QUARANTINE_COLUMNS, run.quarantine)
    _write(out_dir / "handoff_events.csv", HANDOFF_COLUMNS, run.handoff)
    for close_id, rows in sorted(run.snapshots.items()):
        _write(out_dir / f"snapshot_{close_id}.csv", SNAPSHOT_COLUMNS,
               (tuple(map(_cell, r)) for r in rows))
