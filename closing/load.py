"""원천 CSV 적재와 검사 규칙 목록.

1. 데이터셋 폴더와 추가 배치 폴더의 CSV를 모든 열 TEXT로 `stg_*`에 넣는다.
2. 계약 → 담보 → 사건 → 거래 순으로, 테이블마다 정해진 처리 순서대로 staging 행을
   하나씩 `RULES`에 대 본다. 처음 걸린 규칙 하나로 `quarantine`에 보내고, 하나도
   걸리지 않으면 형을 바꿔 통과 테이블에 넣는다. 규칙은 그때까지 통과한 행을 기준으로
   판단한다. 그래서 정상인 두 사건도 거꾸로 도착하면(부활이 먼저, 실효가 나중) 앞의 것이
   격리될 수 있다.
3. `closes.csv`는 통제 파일이라 격리하지 않는다. 행마다 값을 검사해 하나라도 잘못되었으면
   멈추고, 아니면 `closes`에 넣는다(데이터셋 폴더의 것만).

규칙은 (이름, 대상 테이블, SQL 조건, 사유)의 목록이고, 적재 코드는 규칙 이름을 모른다.

폴더·파일·데이터 행이 없거나(추가 배치에 든 제목 줄뿐인 파일도 같다) 파일을 읽지 못할 때,
열 수가 제목 줄과 다른 행, 규칙이 다루지 않는 잘못된 값, 빈 키, 계약·사건이 어디에도 없는
담보·거래는 격리하지 않고 `InputError`로 적재를 멈춘다. 열 수는 규칙보다 먼저 본다.

CSV와 staging은 한 줄씩 읽어 바로 쓴다. 10만 건의 원천 행을 메모리에 모두 올리지 않기 위해서다.
"""
import csv
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, NamedTuple, Sequence

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "sql" / "schema.sql"

META = ("as_of_date", "source_system", "load_batch_id", "created_at", "data_version")
KST = timezone(timedelta(hours=9))
CLOSE_COLUMNS = ("close_id", "as_of_date", "close_type", "cutoff_at", "data_version",
                 "observation_start")


class InputError(ValueError):
    """입력이 잘못되어 마감할 수 없다."""


class Source(NamedTuple):
    table: str          # 통과 테이블. staging은 stg_<table>, CSV는 <table>.csv
    columns: tuple      # CSV 업무 열(메타데이터 열은 META로 뒤에 붙는다)
    integers: tuple     # 통과 테이블에서 정수로 바꿀 열
    dates: tuple        # 달력에 있는 날짜여야 하는 업무 열
    key: tuple          # 행 키(격리 row_key, 재전송 판정)
    loaded_at: str      # 이 행의 적재 시각 열
    order: str          # 처리 순서


SOURCES = (
    Source("contracts",
           ("policy_id", "product_id", "group_id", "issue_date", "birth_date", "entry_age",
            "sex", "term_months", "pay_months", "sum_insured_krw", "risk_class", "channel",
            "payment_method", "pricing_basis", "monthly_premium_krw"),
           ("entry_age", "term_months", "pay_months", "sum_insured_krw",
            "monthly_premium_krw"), ("issue_date", "birth_date"),
           ("policy_id",), "created_at", "created_at, policy_id, stg_id"),
    Source("coverages",
           ("policy_id", "coverage_id", "sum_insured_krw", "monthly_premium_krw"),
           ("sum_insured_krw", "monthly_premium_krw"), (),
           ("policy_id", "coverage_id"), "created_at", "created_at, policy_id, coverage_id, stg_id"),
    Source("events",
           ("event_id", "policy_id", "event_type", "event_date", "loaded_at", "cause"),
           (), ("event_date",),
           ("event_id",), "loaded_at", "loaded_at, event_date, event_id, stg_id"),
    Source("transactions",
           ("event_id", "item", "amount_krw"),
           ("amount_krw",), (),
           ("event_id", "item"), "created_at", "created_at, event_id, item, stg_id"),
)
_BY_TABLE = {s.table: s for s in SOURCES}


def _typed(source: Source, column: str, ref: str) -> str:
    """staging 원문 → 통과 테이블 값. 빈 문자열은 NULL, 정수 열은 숫자가 아니면 NULL.

    NULL은 통과 테이블의 NOT NULL에 걸려 적재가 실패한다. 결측을 0으로 숨기지 않는다.
    """
    value = f"{ref}.{column}"
    if column in source.integers:
        return (f"(CASE WHEN {value} GLOB '[0-9]*' AND {value} NOT GLOB '*[^0-9]*'"
                f" THEN CAST({value} AS INTEGER) END)")
    return f"NULLIF({value}, '')"


def _differs(source: Source, passed: str, ref: str) -> str:
    """통과한 행(passed)과 staging 행(ref)의 업무 열이 하나라도 다르면 참."""
    return " OR ".join(f"{passed}.{c} IS NOT {_typed(source, c, ref)}"
                       for c in source.columns if c not in source.key)


class Rule(NamedTuple):
    name: str
    table: str          # 대상 원천 테이블. 조건은 stg_<table>의 한 행에 대해 평가한다
    sql_where: str
    reason: str


# 이 사건의 날짜 전에 계약이 실효 상태인가(참 1, 거짓 0). 앞선 날짜의 통과한 실효·부활 가운데
# 마지막이 실효라는 뜻이다. 같은 날이면 마감과 같은 순서(부활 다음 실효)로 본다.
_LAPSED = ("((SELECT e.event_type FROM events AS e WHERE e.policy_id = stg_events.policy_id"
           " AND e.event_type IN ('lapse', 'reinstatement')"
           " AND e.event_date < stg_events.event_date"
           " ORDER BY e.event_date DESC, e.event_type = 'lapse' DESC, e.event_id DESC"
           " LIMIT 1) IS 'lapse')")

RULES: list[Rule] = [
    Rule("missing_event_type", "events",
         "TRIM(COALESCE(stg_events.event_type, '')) = ''",
         "종료코드 결측"),
    Rule("unknown_policy_id", "events",
         "NOT EXISTS (SELECT 1 FROM contracts AS c WHERE c.policy_id = stg_events.policy_id)",
         "ID 앞자리 0 누락 등 계약 없음"),
    Rule("duplicate_event_id", "events",
         "EXISTS (SELECT 1 FROM events AS e WHERE e.event_id = stg_events.event_id)",
         "중복 사건 키"),
    Rule("loaded_before_event", "events",
         "substr(stg_events.loaded_at, 1, 10) < stg_events.event_date",
         "보고일이 사건일보다 앞섬"),
    Rule("event_before_issue", "events",
         "stg_events.event_date < (SELECT c.issue_date FROM contracts AS c"
         " WHERE c.policy_id = stg_events.policy_id)",
         "가입 전 사고"),
    Rule("event_after_death", "events",
         "EXISTS (SELECT 1 FROM events AS e WHERE e.policy_id = stg_events.policy_id"
         " AND e.event_type = 'death' AND stg_events.event_date > e.event_date)",
         "사망 후 사건"),
    Rule("premium_after_maturity", "events",
         "stg_events.event_type = 'premium'"
         " AND EXISTS (SELECT 1 FROM events AS e WHERE e.policy_id = stg_events.policy_id"
         " AND e.event_type = 'maturity' AND stg_events.event_date > e.event_date)",
         "만기 후 보험료"),
    Rule("zero_sum_insured", "contracts",
         f"{_typed(_BY_TABLE['contracts'], 'sum_insured_krw', 'stg_contracts')} = 0",
         "가입금액 0"),
    Rule("conflicting_contract_resend", "contracts",
         "EXISTS (SELECT 1 FROM contracts AS c WHERE c.policy_id = stg_contracts.policy_id"
         f" AND ({_differs(_BY_TABLE['contracts'], 'c', 'stg_contracts')}))",
         "속성이 바뀐 재적재"),
    Rule("event_after_termination", "events",
         "EXISTS (SELECT 1 FROM events AS e WHERE e.policy_id = stg_events.policy_id"
         " AND e.event_type IN ('surrender', 'maturity')"
         " AND stg_events.event_date > e.event_date)",
         "해약·만기 후 사건"),
    Rule("reinstatement_without_lapse", "events",
         f"stg_events.event_type = 'reinstatement' AND NOT {_LAPSED}",
         "실효 없는 부활"),
    # 납입기일이 끝난 뒤 부활하면 같은 날 납입완료가 부활보다 먼저 온다. 그래서 납입완료는 뺀다.
    Rule("event_while_lapsed", "events",
         f"stg_events.event_type NOT IN ('reinstatement', 'paid_up') AND {_LAPSED}",
         "실효 중 사건"),
]


def connect() -> sqlite3.Connection:
    """새 임시 DB에 schema.sql을 적용한다. 커지면 디스크로 넘치고, 닫으면 지워진다."""
    db = sqlite3.connect("")
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    return db


def _cannot_read(path, error: Exception) -> InputError:
    return InputError(f"{path}: 읽지 못한다({error})")


def _read_csv(path: Path, expected: tuple, needs_rows: bool) -> Iterator[tuple]:
    """데이터 행을 expected 열 순서의 값으로 하나씩 내준다. 빈 파일은 끝까지 읽고 나서 안다.

    열 수가 제목 줄과 다른 행은 어느 칸이 빠졌거나 남는지 알 수 없으므로 격리하지 않고 멈춘다.
    """
    try:
        with open(path, encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, [])
            if tuple(header) != expected:
                raise InputError(f"{path}: 열이 {expected}가 아니다: {header}")
            empty = True
            for row in reader:
                if not row:         # 빈 줄
                    continue
                if len(row) != len(expected):
                    raise InputError(f"{path} {reader.line_num}번째 줄: 열이 {len(expected)}개가"
                                     f" 아니라 {len(row)}개다")
                empty = False
                yield tuple(row)
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        raise _cannot_read(path, e) from e
    if needs_rows and empty:
        raise InputError(f"{path}: 데이터 행이 없다")


def _stage(db, source: Source, path: Path, needs_rows: bool) -> None:
    if not path.exists():
        return
    columns = source.columns + META
    db.executemany(
        f"INSERT INTO stg_{source.table} ({', '.join(columns)})"
        f" VALUES ({', '.join('?' * len(columns))})",
        _read_csv(path, columns, needs_rows))


def _is_blank(value: str) -> bool:
    """비었거나 빈칸뿐인가. 종료코드 결측 규칙과 같은 기준이다."""
    return not value.strip(" ")


def _is_cutoff(value: str) -> bool:
    """`YYYY-MM-DDTHH:MM:SS+09:00` 모양이고 한국 시각으로 바꿀 수 있는가. 시간대는 달라도 된다."""
    if len(value) != 25:        # 시간대에 초가 붙은 +09:00:30은 받지 않는다
        return False
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None or moment.isoformat(timespec="seconds") != value:
            return False
        moment.astimezone(KST)
        return True
    except (ValueError, OverflowError):
        return False


def _checked_closes(path: Path) -> Iterator[tuple]:
    seen = set()
    for row in _read_csv(path, CLOSE_COLUMNS, True):
        close = dict(zip(CLOSE_COLUMNS, row))
        bad = next((c for c in CLOSE_COLUMNS if _is_blank(close[c])), None)
        if bad is None and close["close_type"] not in ("initial", "reclose"):
            bad = "close_type"
        if bad is None:
            bad = next((c for c in ("as_of_date", "observation_start")
                        if not _is_date(close[c])), None)
        if bad is None and not _is_cutoff(close["cutoff_at"]):
            bad = "cutoff_at"
        if bad is not None:
            raise InputError(f"{path} {close['close_id']}: {bad}의 값 '{close[bad]}'은 비어 있거나"
                             " 허용하지 않는 값이다")
        if close["close_id"] in seen:
            raise InputError(f"{path} {close['close_id']}: 같은 close_id가 둘 이상 있다")
        seen.add(close["close_id"])
        yield row


def _load_closes(db, path: Path) -> None:
    db.executemany(
        f"INSERT INTO closes ({', '.join(CLOSE_COLUMNS)})"
        f" VALUES ({', '.join('?' * len(CLOSE_COLUMNS))})",
        _checked_closes(path))


def _matches(db, rule: Rule, stg_id: int) -> bool:
    sql = f"SELECT 1 FROM stg_{rule.table} WHERE stg_id = ? AND ({rule.sql_where})"
    return db.execute(sql, (stg_id,)).fetchone() is not None


def _row_key(source: Source, record: dict) -> str:
    return "|".join(record[k] for k in source.key) or f"stg_id={record['stg_id']}"


def _quarantine(db, source: Source, record: dict, hit: Rule) -> None:
    raw = {k: v for k, v in record.items() if k != "stg_id"}
    db.execute(
        "INSERT INTO quarantine (source_table, row_key, load_batch_id, loaded_at, rule,"
        " reason, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (source.table, _row_key(source, record), record["load_batch_id"],
         record[source.loaded_at], hit.name, hit.reason, json.dumps(raw, ensure_ascii=False)))


def _is_date(value: str) -> bool:
    """`YYYY-MM-DD`이고 달력에 있는 날짜인가."""
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _accept(db, source: Source, record: dict) -> None:
    """통과 테이블에 넣는다. 같은 키의 행이 이미 있으면 같은 내용일 때만 재전송으로 센다."""
    for column in source.key:
        if _is_blank(record[column]):
            raise InputError(f"{source.table}.csv(배치 {record['load_batch_id']}, stg_id="
                             f"{record['stg_id']}): 키 {column}이 비어 있다")
    for column in source.dates:
        if not _is_date(record[column]):
            raise InputError(f"{source.table} {_row_key(source, record)}: {column}"
                             f" '{record[column]}'은 달력에 있는 YYYY-MM-DD 날짜가 아니다")
    columns = source.columns + META
    stg = f"stg_{source.table}"
    try:
        inserted = db.execute(
            f"INSERT INTO {source.table} ({', '.join(columns)})"
            f" SELECT {', '.join(_typed(source, c, stg) for c in columns)}"
            f" FROM {stg} WHERE stg_id = ? ON CONFLICT DO NOTHING",
            (record["stg_id"],)).rowcount
    except sqlite3.IntegrityError as e:
        raise InputError(f"{source.table} {_row_key(source, record)}: 비어 있거나 허용하지 않는"
                         f" 값이 있다({' '.join(str(e).split())})") from e
    if inserted:
        return
    same_key = " AND ".join(f"p.{k} = s.{k}" for k in source.key)
    conflict = db.execute(
        f"SELECT 1 FROM {source.table} AS p JOIN {stg} AS s ON {same_key}"
        f" WHERE s.stg_id = ? AND ({_differs(source, 'p', 's')})",
        (record["stg_id"],)).fetchone()
    if conflict is not None:
        raise InputError(f"{source.table} {_row_key(source, record)}: 같은 키로 내용이 다른 행이"
                         " 왔는데 이를 거르는 규칙이 없다")
    db.execute(
        "INSERT INTO resends (source_table, row_key, load_batch_id, loaded_at)"
        " VALUES (?, ?, ?, ?)",
        (source.table, _row_key(source, record), record["load_batch_id"],
         record[source.loaded_at]))


def _process(db, source: Source, after_stg_id: int) -> None:
    rules = [r for r in RULES if r.table == source.table]
    cursor = db.execute(
        f"SELECT * FROM stg_{source.table} WHERE stg_id > ? ORDER BY {source.order}",
        (after_stg_id,))
    names = [d[0] for d in cursor.description]
    # 읽는 동안 staging은 바뀌지 않는다. 통과·격리·재전송 테이블에만 쓰고, 커밋은 적재 끝에 한다
    for values in cursor:
        record = dict(zip(names, values))
        hit = next((r for r in rules if _matches(db, r, record["stg_id"])), None)
        if hit is None:
            _accept(db, source, record)
        else:
            _quarantine(db, source, record, hit)


def _check_files(dataset_dir: Path, extra_batches: Sequence[Path]) -> None:
    """입력이 없는데 0건으로 마감하지 않도록, 읽기 전에 폴더와 파일이 있는지 본다."""
    for folder in (dataset_dir, *extra_batches):
        if not folder.is_dir():
            raise InputError(f"{folder}: 폴더가 없다")
    names = [f"{s.table}.csv" for s in SOURCES]
    missing = [n for n in (*names, "closes.csv") if not (dataset_dir / n).is_file()]
    if missing:
        raise InputError(f"{dataset_dir}: 데이터셋에 필요한 파일이 없다: {', '.join(missing)}")
    for folder in extra_batches:
        if not any((folder / n).is_file() for n in names):
            raise InputError(f"{folder}: 추가 배치에 원천 CSV가 하나도 없다({', '.join(names)})")


def _check_orphans(db) -> None:
    """담보의 계약과 거래의 사건은 통과했거나 격리되어 있어야 한다.

    격리된 계약의 담보와 격리된 사건의 거래는 통과로 남고, 마감은 격리 행 때문에 보류가 된다.
    """
    for table, key, parent in (("coverages", "policy_id", "contracts"),
                               ("transactions", "event_id", "events")):
        source = _BY_TABLE[table]
        rows = db.execute(
            f"SELECT {', '.join(source.key)} FROM {table} AS t WHERE NOT EXISTS"
            f" (SELECT 1 FROM {parent} AS p WHERE p.{key} = t.{key})"
            f" AND NOT EXISTS (SELECT 1 FROM quarantine AS q"
            f" WHERE q.source_table = '{parent}' AND q.row_key = t.{key})"
            f" ORDER BY {', '.join(source.key)}").fetchall()
        if rows:
            raise InputError(f"{table}: {parent}에 없는 {key}를 가리키는 행이 {len(rows)}행 있다"
                             f"(첫 행 {'|'.join(rows[0])})")


def load(db: sqlite3.Connection, dataset_dir: Path, extra_batches: Sequence[Path] = ()) -> None:
    """데이터셋과 추가 배치를 staging에 넣고 규칙으로 통과·격리를 나눈다.

    데이터셋 폴더에는 원천 CSV 4개와 closes.csv가 모두 있어야 하고, 거래 말고는 데이터 행이
    있어야 한다. 추가 배치는 있는 CSV만 읽고(오류 배치는 계약·사건만 있다), 있는 CSV에는 모두
    데이터 행이 있어야 한다. 보낼 것이 없는 테이블은 파일을 뺀다. 실패하면 DB에 아무 행도
    남기지 않는다.
    """
    dirs = [Path(dataset_dir), *(Path(d) for d in extra_batches)]
    try:
        _check_files(dirs[0], dirs[1:])
    except OSError as e:
        raise _cannot_read(e.filename, e) from e
    with db:
        starts = {s.table: db.execute(f"SELECT COALESCE(MAX(stg_id), 0) FROM stg_{s.table}")
                  .fetchone()[0] for s in SOURCES}
        for d in dirs:
            for source in SOURCES:
                _stage(db, source, d / f"{source.table}.csv",
                       needs_rows=d is not dirs[0] or source.table != "transactions")
        _load_closes(db, Path(dataset_dir) / "closes.csv")
        for source in SOURCES:
            _process(db, source, starts[source.table])
        _check_orphans(db)


def batch_counts(db: sqlite3.Connection) -> list[tuple[str, int, int, int]]:
    """배치별 (load_batch_id, 원천 행, 통과 행, 격리 행).

    세 수를 서로 다른 테이블에서 따로 센다. 원천 = staging, 통과 = 통과 테이블과
    재전송 기록, 격리 = quarantine. 그래야 원천 = 통과 + 격리가 검사가 된다.
    """
    parts = [f"SELECT load_batch_id, 'source' AS kind FROM stg_{s.table}" for s in SOURCES]
    parts += [f"SELECT load_batch_id, 'passed' FROM {s.table}" for s in SOURCES]
    parts += ["SELECT load_batch_id, 'passed' FROM resends",
              "SELECT load_batch_id, 'quarantined' FROM quarantine"]
    sql = ("SELECT load_batch_id, SUM(kind = 'source'), SUM(kind = 'passed'),"
           " SUM(kind = 'quarantined') FROM (" + " UNION ALL ".join(parts) + ")"
           " GROUP BY load_batch_id ORDER BY load_batch_id")
    return [tuple(r) for r in db.execute(sql).fetchall()]
