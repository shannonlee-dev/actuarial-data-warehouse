"""SQL Server 실행 도구. SQLite와 따로 구현한 T-SQL로 같은 원천을 마감하고 결과를 대조한다.

    python3 sqlserver.py up --accept-eula       # 컨테이너를 만들어 켠다
    python3 sqlserver.py close <dataset_dir> [--with <batch_dir>] [--out <dir>]
    python3 sqlserver.py verify <dataset_dir> [--with <batch_dir>]     # 두 엔진의 결과를 견준다
    python3 sqlserver.py down                   # 이 도구가 만든 컨테이너만 지운다

규칙, 값의 검사, 마감 계산은 모두 `sqlserver/*.sql`에 있다. 이 파일은 CSV를 컨테이너에 복사하고,
SQL을 실행하고, 보고 뷰의 행을 결과 CSV로 적고, 오류를 전한다. close의 기본 출력 폴더는
`var/sqlserver/<실행 이름>`이다. verify는 같은 데이터를 SQLite(closing/)와 SQL Server로 각각 마감해
결과 파일을 바이트로 견주고, 하나라도 다르거나 한쪽이라도 멈추면 종료 코드 1로 끝난다.

접속은 `docker exec`로만 하고 포트를 열지 않는다. 비밀번호는
`var/mssql.env`(권한 600)와 컨테이너 안에만 있고, 명령줄에는 나타나지 않는다.
"""
import argparse
import csv
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from itertools import zip_longest
from pathlib import Path
from typing import Callable, Iterator, Sequence

from closing.close import run_closes, write_results
from closing.load import CLOSE_COLUMNS, META, SOURCES

ROOT = Path(__file__).resolve().parent
SCRIPTS = ROOT / "sqlserver"
LOAD_SCRIPTS = ("01_schema.sql", "02_load.sql")
QUARANTINE_SCRIPTS = ("03_quarantine.sql",)
CLOSE_SCRIPTS = ("04_close.sql", "05_report.sql")
DATABASE_PREFIX = "actuary"
LARGE_GROUP = 50_000      # 이어진 사건이 이보다 많으면 경고한다. 5만 행에 20초쯤 걸린다
ENV_FILE = ROOT / "var" / "mssql.env"

CONTAINER = "actuary-warehouse-mssql"
IMAGE = ("mcr.microsoft.com/mssql/server@sha256:"
         "aa8b3d8c1fcfbc2613c30c9f47df4cdb83cca7d1af3793809be23d9268dc8aff")
READY_SECONDS = 180
UP = "python3 sqlserver.py up --accept-eula"
EULA = f"""SQL Server 2022 Developer Edition은 무료지만 개발·시험에만 쓸 수 있고, 마이크로소프트
사용권에 동의해야 한다. 사용권: https://go.microsoft.com/fwlink/?linkid=857698
동의하면 다음 명령으로 켠다: {UP}
"""

# 비밀번호를 컨테이너 안의 셸이 환경변수로 넘긴다. 바깥의 명령줄에는 변수 이름만 보인다
SQLCMD = ('SQLCMDPASSWORD="$MSSQL_SA_PASSWORD" exec /opt/mssql-tools18/bin/sqlcmd "$@"',
          "sqlcmd", "-S", "localhost", "-U", "sa", "-C", "-I", "-b", "-r1", "-f", "65001",
          "-y", "0")
INPUT_ERROR = 50001         # clean.stop_load가 "입력이 잘못되었다"는 뜻으로 내는 번호
CLOSE_ERROR = 50002         # calc.stop_close가 "마감 계산이 어긋났다"는 뜻으로 내는 번호
WARNING = "경고: "          # 스크립트가 보내는 경고의 첫머리

# bcp로 질의 결과의 바이트를 표준 출력에 그대로 흘린다. 서식 파일은 길이나 구분자를 붙이지 말라는
# 뜻이다. bcp는 비밀번호를 환경변수로 받지 않으므로 표준 입력으로 준다. printf는 셸에 든 명령이라
# 프로세스 목록에 나타나지 않는다. bcp의 안내는 오류 출력으로 보낸다.
BCP = ("""exec 3>&1 1>&2
format=$(mktemp); trap 'rm -f "$format"' EXIT
printf '14.0\\n1\\n1 SQLBINARY 0 0 "" 1 record ""\\n' > "$format"
printf '%s\\n' "$MSSQL_SA_PASSWORD" | /opt/mssql-tools18/bin/bcp "$2" queryout /dev/fd/3 \
    -f "$format" -S localhost -d "$1" -U sa -u -a 32768""", "bcp")
# 이번 실행의 사본을 지운다. 강제로 끝난 실행은 사본을 남기므로 하루 넘은 것도 함께 지운다. 동시에
# 도는 다른 실행의 사본은 하루가 되지 않아 남는다.
REMOVE_COPIES = """rm -rf "$1"
find /tmp -maxdepth 1 -type d -regextype posix-extended -regex '/tmp/load-[0-9a-f]{16}' \\
    -mmin +1440 -exec rm -rf {} +"""
EXPORT_CHUNK = 1 << 22      # 내보낼 때 한 번에 읽는 바이트


class ServerInputError(ValueError):
    """입력이 잘못되어 적재를 멈췄다."""


class ServerUnavailable(RuntimeError):
    """Docker나 서버를 쓸 수 없다. 문구에 무엇을 해야 하는지 적는다."""


class ServerError(RuntimeError):
    """입력 탓이 아닌 SQL 실행 실패. 증감이 기말과 맞지 않는 것도 여기에 든다."""


class EngineStopped(RuntimeError):
    """대조하는 두 엔진 가운데 한쪽이나 양쪽이 마감을 마치지 못했다. 문구에 어느 쪽인지 적는다."""


# ---------------------------------------------------------------- 컨테이너
def _docker(*args, text_in: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["docker", *args], input=text_in, capture_output=True,
                              encoding="utf-8")
    except FileNotFoundError:
        raise ServerUnavailable("docker 명령이 없다. Docker를 설치하고 켠 뒤"
                                f" {UP} 를 실행한다") from None


def _state() -> str:
    """이 도구의 컨테이너가 running | stopped | absent 가운데 무엇인가."""
    result = _docker("inspect", "--type", "container", "--format", "{{.State.Running}}",
                     CONTAINER)
    if result.returncode == 0:
        return "running" if result.stdout.strip() == "true" else "stopped"
    if "no such" in result.stderr.lower():
        return "absent"
    raise ServerUnavailable("Docker에 연결하지 못했다. Docker를 켠 뒤 다시 실행한다"
                            f" ({_one_line(result.stderr)})")


def _write_env_file() -> None:
    """무작위 비밀번호가 든 환경 파일을 본인만 읽을 수 있게 만든다. 있으면 그대로 쓴다."""
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        ENV_FILE.chmod(0o600)
        return
    with open(fd, "w", encoding="utf-8") as f:
        # 앞 세 글자는 서버의 암호 규칙(대문자·소문자·숫자)을 늘 만족하기 위한 것이다
        f.write("ACCEPT_EULA=Y\nMSSQL_PID=Developer\nMSSQL_MEMORY_LIMIT_MB=5120\n"
                f"MSSQL_SA_PASSWORD=Aa1{secrets.token_urlsafe(24)}\n")


def _run_command() -> list[str]:
    return ["run", "--detach", "--name", CONTAINER, "--memory", "6g",
            "--env-file", str(ENV_FILE), IMAGE]


def up() -> None:
    state = _state()
    if state == "absent":
        _write_env_file()
        started = _docker(*_run_command())
    elif state == "stopped":
        started = _docker("start", CONTAINER)
    if state != "running" and started.returncode:
        raise ServerUnavailable(f"컨테이너를 켜지 못했다: {_one_line(started.stderr)}")
    deadline = time.monotonic() + READY_SECONDS
    while not is_up():
        if time.monotonic() > deadline:
            raise ServerUnavailable(f"{READY_SECONDS}초를 기다려도 서버가 답하지 않는다."
                                    f" docker logs {CONTAINER} 로 원인을 본다")
        time.sleep(1)


def down() -> bool:
    """컨테이너와 비밀번호 파일을 지운다. 지울 컨테이너가 없었으면 False."""
    existed = _state() != "absent"
    if existed:
        removed = _docker("rm", "--force", "--volumes", CONTAINER)
        if removed.returncode:
            raise ServerUnavailable(f"컨테이너를 지우지 못했다: {_one_line(removed.stderr)}")
    ENV_FILE.unlink(missing_ok=True)
    return existed


def is_up() -> bool:
    """컨테이너가 켜져 있고 서버가 질의에 답하는가."""
    try:
        return _state() == "running" and _sqlcmd("master", "SELECT 1;").returncode == 0
    except ServerUnavailable:
        return False


def _require_running() -> None:
    if _state() != "running":
        raise ServerUnavailable(f"SQL Server가 꺼져 있다. {UP} 로 켠다")


# ---------------------------------------------------------------- SQL 실행
def _one_line(text: str) -> str:
    return " ".join(text.split())


def _sqlcmd(database: str, sql: str, *options: str) -> subprocess.CompletedProcess:
    return _docker(*_sqlcmd_args(database, *options), text_in=sql)


def _sqlcmd_args(database: str, *options: str) -> list[str]:
    return ["exec", "--interactive", CONTAINER, "bash", "-c", *SQLCMD,
            "-d", database, *options, "-i", "/dev/stdin"]


def _sqlcmd_with_warnings(database: str, sql: str, *options: str) -> subprocess.CompletedProcess:
    """_sqlcmd와 같지만 출력은 버리고, 스크립트가 보낸 경고를 끝나기 전에 바로 알린다."""
    args = ["docker", *_sqlcmd_args(database, *options)]
    with tempfile.TemporaryFile("w+", encoding="utf-8") as script:
        script.write(sql)
        script.seek(0)
        with subprocess.Popen(args, stdin=script, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, encoding="utf-8") as process:
            lines = []
            for line in process.stderr:
                lines.append(line)
                if line.startswith(WARNING):
                    print(line.rstrip(), file=sys.stderr, flush=True)
    return subprocess.CompletedProcess(args, process.returncode, "", "".join(lines))


def _run(database: str, sql: str, *options: str) -> str:
    """SQL을 실행하고 출력을 돌려준다."""
    return _output(_sqlcmd(database, sql, *options))


def _output(result: subprocess.CompletedProcess) -> str:
    """성공했으면 출력. 스크립트가 입력을 거절했으면 ServerInputError를 낸다."""
    if result.returncode == 0:
        return result.stdout
    # "Msg 번호, Level …, Line n" 다음 줄부터 문구다. 뒤에 붙는 오류는 앞의 것 때문에 생긴다
    found = re.search(r"^Msg (\d+), Level [^\n]*\n(.*?)(?=^Msg \d+, Level |\Z)", result.stderr,
                      re.M | re.S)
    if found is None:
        raise ServerUnavailable(f"SQL Server에 접속하지 못했다. {UP} 로 켜져 있는지 확인한다"
                                f" ({_one_line(result.stderr)})")
    if int(found[1]) == INPUT_ERROR:
        raise ServerInputError(_one_line(found[2]))
    if int(found[1]) == CLOSE_ERROR:
        raise ServerError(_one_line(found[2]))
    raise ServerError(f"SQL 실행 실패({found[1]}): {_one_line(found[2])}")


def query(database: str, sql: str) -> list[list[str | None]]:
    """SELECT 하나를 실행해 행마다 값의 글자를 돌려준다. NULL은 None이다.

    열마다 서로 다른 이름이 있어야 하고, UNION은 FROM (…) 안에 넣어야 한다(FOR JSON의 제약).
    끝의 빈칸이나 줄바꿈이 sqlcmd의 표에서 사라지지 않게 결과를 JSON으로 묶고 16진수로 받는다.
    FOR JSON의 긴 결과를 UTF-8 varchar로 바꾸면 조각의 경계에 걸린 한글이 깨지므로
    nvarchar(UTF-16) 그대로 받는다.
    """
    output = _run(database, f"""SET NOCOUNT ON;
DECLARE @json nvarchar(max) = (SELECT ({sql.strip().rstrip(";")}
    FOR JSON PATH, INCLUDE_NULL_VALUES));
SELECT CONVERT(varchar(8000), SUBSTRING(CAST(@json AS varbinary(max)), value, 4000), 2)
FROM GENERATE_SERIES(CAST(1 AS bigint), CAST(DATALENGTH(@json) AS bigint), CAST(4000 AS bigint))
ORDER BY value;
""", "-x")
    text = bytes.fromhex(output).decode("utf-16-le")
    return [[None if v is None else str(v) for v in row.values()]
            for row in json.loads(text or "[]")]


# ---------------------------------------------------------------- 적재
def _database_name(dataset_dir: Path, extra_batches: Sequence[Path]) -> str:
    """실행 이름(데이터셋과 배치의 폴더 이름)마다 하나인 데이터베이스 이름.

    폴더 이름의 글자를 SQL에 그대로 쓰지 않는다. 바뀐 글자 때문에 겹치지 않도록 해시를 붙인다.
    """
    label = "/".join(Path(d).resolve().name for d in (dataset_dir, *extra_batches))
    safe = re.sub(r"[^A-Za-z0-9]+", "_", label).strip("_")[:60]
    return f"{DATABASE_PREFIX}_{safe}_{hashlib.sha256(label.encode()).hexdigest()[:8]}"


def _cannot_read(path, error: Exception) -> ServerInputError:
    return ServerInputError(f"{path}: 읽지 못한다({error})")


def _lines(f, path: Path) -> Iterator[str]:
    for line in f:
        if "\0" in line:
            raise ServerInputError(f"{path}: NUL 문자가 있다")
        yield line


def _csv_rows(path: Path, expected: tuple) -> Iterator[list[str]]:
    """제목 줄과 빈 줄이 아닌 행. 제목 줄과 행마다 열 수를 확인한다."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            reader = csv.reader(_lines(f, path))
            header = next(reader, [])
            if tuple(header) != expected:
                raise ServerInputError(f"{path}: 열이 {expected}가 아니다: {header}")
            yield header
            for row in reader:
                if not row:
                    continue
                if len(row) != len(expected):
                    raise ServerInputError(f"{path} {reader.line_num}번째 줄: 열이"
                                           f" {len(expected)}개가 아니라 {len(row)}개다")
                yield row
    except (OSError, UnicodeDecodeError, csv.Error) as e:
        raise _cannot_read(path, e) from e


def _copy_csv(source: Path, target: Path, expected: tuple) -> None:
    """값을 바꾸지 않고 복사한다.

    BULK INSERT는 줄 끝을 한 가지만 알고 빈 줄을 읽지 못하므로, 줄 끝을 LF로 맞추고 빈 줄을
    뺀다. 저장소의 CSV는 이미 그런 모양이라 사본이 원본과 바이트까지 같다.
    """
    with open(target, "w", encoding="utf-8", newline="") as out:
        csv.writer(out, lineterminator="\n").writerows(_csv_rows(source, expected))
    target.chmod(0o644)         # 컨테이너 안의 서버 계정이 읽을 수 있어야 한다


def _source_files(folder: Path, is_dataset: bool) -> dict[str, tuple]:
    """폴더에서 읽을 파일의 이름과 열. 있어야 할 폴더나 파일이 없으면 멈춘다."""
    wanted = {s.table: s.columns + META for s in SOURCES}
    if is_dataset:
        wanted["closes"] = CLOSE_COLUMNS
    try:
        if not folder.is_dir():
            raise ServerInputError(f"{folder}: 폴더가 없다")
        found = {name: columns for name, columns in wanted.items()
                 if (folder / f"{name}.csv").exists()}
    except OSError as e:
        raise _cannot_read(folder, e) from e
    if is_dataset and len(found) < len(wanted):
        missing = ", ".join(f"{name}.csv" for name in wanted if name not in found)
        raise ServerInputError(f"{folder}: 데이터셋에 필요한 파일이 없다: {missing}")
    if not found:
        raise ServerInputError(f"{folder}: 추가 배치에 원천 CSV가 하나도 없다")
    return found


def _copy_sources(dataset_dir: Path, extra_batches: Sequence[Path], target: Path) -> None:
    """데이터셋은 target/0, 추가 배치는 target/1부터 복사한다."""
    for number, folder in enumerate((dataset_dir, *extra_batches)):
        files = _source_files(folder, is_dataset=number == 0)
        copy = target / str(number)
        copy.mkdir()
        copy.chmod(0o755)
        for name, columns in files.items():
            _copy_csv(folder / f"{name}.csv", copy / f"{name}.csv", columns)


def _drop_sql(database: str) -> str:
    return (f"IF DB_ID('{database}') IS NOT NULL BEGIN"
            f" ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE;"
            f" DROP DATABASE [{database}]; END;\nGO\n")


def _scripts(names: Sequence[str]) -> str:
    """이어 붙인 스크립트. 스크립트는 저마다 GO로 끝난다."""
    return "".join((SCRIPTS / name).read_text(encoding="utf-8") for name in names)


def _build(dataset_dir: Path, extra_batches: Sequence[Path], last_step: str) -> tuple[str, dict]:
    """새 데이터베이스에서 last_step("격리"나 "마감")까지 한 뒤 (그 이름, 단계별 초)를 돌려준다.

    같은 이름의 데이터베이스는 지우고 다시 만든다. 멈추면 데이터베이스를 남기지 않는다.
    """
    _require_running()
    dataset_dir, extra_batches = Path(dataset_dir), [Path(b) for b in extra_batches]
    database = _database_name(dataset_dir, extra_batches)
    folder = f"/tmp/load-{secrets.token_hex(8)}"
    create = (f"{_drop_sql(database)}"
              f"CREATE DATABASE [{database}] COLLATE Latin1_General_100_BIN2_UTF8;\n"
              f"ALTER DATABASE [{database}] SET RECOVERY SIMPLE;\nGO\nUSE [{database}];\nGO\n")
    steps = [("적재", "master", create + _scripts(LOAD_SCRIPTS)),
             ("격리", database, _scripts(QUARANTINE_SCRIPTS))]
    if last_step == "마감":
        steps.append(("마감", database, _scripts(CLOSE_SCRIPTS) + "EXEC calc.run_closes;\nGO\n"))
    seconds = {}
    try:
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp).chmod(0o755)
                _copy_sources(dataset_dir, extra_batches, Path(tmp))
                copied = _docker("cp", tmp, f"{CONTAINER}:{folder}")
            if copied.returncode:
                raise ServerError(f"컨테이너에 복사하지 못했다: {_one_line(copied.stderr)}")
            seconds["복사"] = time.monotonic() - started
            for name, connect_to, sql in steps:
                started = time.monotonic()
                _output(_sqlcmd_with_warnings(
                    connect_to, sql, "-v", f"folder={folder}", f"batches={len(extra_batches)}",
                    f"large_group={LARGE_GROUP}"))
                seconds[name] = time.monotonic() - started
        finally:
            _docker("exec", "--user", "0", CONTAINER, "bash", "-c", REMOVE_COPIES, "rm", folder)
    except ServerInputError as e:
        _run("master", _drop_sql(database))
        # 컨테이너 안의 폴더 번호(0/, 1/…)를 원래 폴더로 바꿔 알린다
        folders = (dataset_dir, *extra_batches)
        raise ServerInputError(re.sub(r"\A(\d+)(?=/\w+\.csv: )",
                                      lambda m: str(folders[int(m[1])]), str(e))) from None
    except BaseException:
        _run("master", _drop_sql(database))
        raise
    return database, seconds


def load_dataset(dataset_dir: Path, extra_batches: Sequence[Path] = ()) -> str:
    """데이터셋과 추가 배치를 새 데이터베이스에 적재하고 격리한 뒤 그 이름을 돌려준다."""
    return _build(dataset_dir, extra_batches, "격리")[0]


# ---------------------------------------------------------------- 마감과 내보내기
def _rows(database: str, source: str, columns: Sequence[str]) -> Iterator[tuple[str, ...]]:
    """보고 뷰의 행을 row_no 순서로 하나씩 내준다. 전체를 메모리에 올리지 않는다.

    값마다 뒤에 NUL을 붙여 이어 받는다. 원천에 NUL이 있으면 적재가 멈추므로 값과 헷갈리지 않는다.
    """
    values = ", CHAR(0), ".join(f"[{c}]" for c in columns)
    sql = (f"SELECT CAST(CONCAT({values}, CHAR(0)) AS varbinary(max)) AS record"
           f" FROM {source} ORDER BY row_no")
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as notes:
        with subprocess.Popen(["docker", "exec", CONTAINER, "bash", "-c", *BCP, database, sql],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=notes) as process:
            count, fields, rest = 0, [], b""
            while chunk := process.stdout.read(EXPORT_CHUNK):
                complete, nul, rest = (rest + chunk).rpartition(b"\0")
                if nul:
                    fields += complete.decode("utf-8").split("\0")
                whole = len(fields) // len(columns)
                yield from zip(*[iter(fields[:whole * len(columns)])] * len(columns))
                count += whole
                fields = fields[whole * len(columns):]
        notes.seek(0)
        text = notes.read()
    copied = re.search(r"(\d+) rows copied", text)
    # 중간에 끊긴 파일을 온전한 결과로 쓰지 않도록 서버가 보낸 행 수와 맞춘다
    if process.returncode or copied is None or int(copied[1]) != count or fields or rest:
        raise ServerError(f"{source}를 내보내지 못했다: {_one_line(text)}")


def _export(database: str, out_dir: Path) -> None:
    """보고 뷰를 결과 CSV로 적는다. 다 적은 다음에 out_dir로 옮긴다.

    파일 이름은 closing/close.py의 write_results와 같다. 제목 줄은 뷰의 열 이름이다.
    """
    sources = {f"{name}.csv": f"report.{name}" for name in (
        "close_summary", "rollforward", "reclose_diff", "quarantine", "handoff_events")}
    for close_no, close_id in query(database, "SELECT close_no, close_id FROM calc.closes"):
        if "/" in close_id:
            raise ServerInputError(f"closes: '{close_id}'은 파일 이름에 쓸 수 없는 close_id다")
        sources[f"snapshot_{close_id}.csv"] = f"report.snapshot({close_no})"
    columns = {}
    for name, column in query(database, """
            SELECT OBJECT_NAME(object_id) AS name, c.name AS column_name FROM sys.columns AS c
            WHERE OBJECT_SCHEMA_NAME(object_id) = 'report' AND c.name <> 'row_no'
            ORDER BY object_id, column_id"""):
        columns.setdefault(f"report.{name}", []).append(column)

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir, prefix=".writing-") as tmp:
        for name, source in sources.items():
            header = columns[source.partition("(")[0]]
            with open(Path(tmp) / name, "w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f, lineterminator="\n")
                writer.writerow(header)
                writer.writerows(_rows(database, source, header))
        for old in out_dir.glob("snapshot_*.csv"):
            old.unlink()
        for name in sources:
            os.replace(Path(tmp) / name, out_dir / name)


def _run_name(dataset_dir: Path, extra_batches: Sequence[Path]) -> str:
    """결과 폴더 이름. 예: fixed20, fixed20+B-ERR"""
    return "+".join(Path(d).resolve().name for d in (dataset_dir, *extra_batches))


def close_dataset(dataset_dir: Path, extra_batches: Sequence[Path],
                  out_dir: Path) -> dict[str, float]:
    """SQL Server에서 마감하고 결과 CSV를 out_dir에 쓴다. 단계별로 걸린 초를 돌려준다.

    이전 실행의 스냅샷 파일은 지운다. 데이터베이스는 살펴볼 수 있게 남긴다.
    """
    database, seconds = _build(dataset_dir, extra_batches, "마감")
    started = time.monotonic()
    _export(database, Path(out_dir))
    seconds["내보내기"] = time.monotonic() - started
    return seconds


# ---------------------------------------------------------------- 대조
def compare_results(expected: Path, actual: Path) -> list[str]:
    """두 결과 폴더에서 다른 파일마다 이름과 첫 차이. 파일과 바이트가 모두 같으면 빈 목록이다."""
    differences = []
    names = {p.name for folder in (expected, actual) for p in Path(folder).iterdir()}
    for name in sorted(names):
        paths = Path(expected) / name, Path(actual) / name
        if not all(p.is_file() for p in paths):
            engine = "SQL Server" if paths[0].is_file() else "SQLite"
            differences.append(f"{name}: {engine} 쪽에 없다")
            continue
        with open(paths[0], "rb") as a, open(paths[1], "rb") as b:
            for number, (left, right) in enumerate(zip_longest(a, b, fillvalue=b""), start=1):
                if left != right:
                    differences.append(f"{name}: {number}번째 줄이 다르다."
                                       f" SQLite {left.decode('utf-8', 'replace')[:300]!r},"
                                       f" SQL Server {right.decode('utf-8', 'replace')[:300]!r}")
                    break
    return differences


def _seconds_text(seconds: dict[str, float]) -> str:
    return ", ".join(f"{name} {value:.1f}초" for name, value in seconds.items())


def verify(dataset_dir: Path, extra_batches: Sequence[Path] = (),
           tell: Callable[[str], None] = lambda line: None) -> list[str]:
    """두 엔진으로 각각 마감해 결과를 견준다. 다른 파일의 이름과 첫 차이, 같으면 빈 목록.

    결과를 서로 옮기거나 맞추지 않는다. tell에는 걸린 시간과 견준 파일 수를 알린다. 한쪽이 멈춰도
    다른 쪽까지 돌려, 어느 엔진이 왜 멈췄는지를 EngineStopped로 알린다.
    """
    stopped = {}
    with tempfile.TemporaryDirectory() as tmp:
        expected, actual = Path(tmp) / "sqlite", Path(tmp) / "sqlserver"
        # 서버가 꺼져 있으면 SQLite로 오래 계산하기 전에 알 수 있도록 서버부터 돌린다
        try:
            tell(f"SQL Server: {_seconds_text(close_dataset(dataset_dir, extra_batches, actual))}")
        except (ServerInputError, ServerError, OSError) as e:
            stopped["SQL Server"] = e
        started = time.monotonic()
        try:
            write_results(run_closes(Path(dataset_dir), extra_batches), expected)
            tell(f"SQLite: 전체 {time.monotonic() - started:.1f}초")
        except (ValueError, OSError, sqlite3.Error) as e:
            stopped["SQLite"] = e
        if len(stopped) == 2:
            raise EngineStopped("두 엔진이 모두 멈췄다. "
                                + " ".join(f"{engine}: {e}" for engine, e in stopped.items()))
        for engine, e in stopped.items():
            raise EngineStopped(f"{engine}만 멈췄다: {e}") from e
        differences = compare_results(expected, actual)
        files = list(expected.iterdir())
        tell(f"견준 파일 {len(files)}개, {sum(f.stat().st_size for f in files):,}바이트")
    return differences


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="SQL Server에서 마감하고 SQLite 결과와 대조한다.")
    commands = parser.add_subparsers(dest="command", required=True)
    up_parser = commands.add_parser("up", help="컨테이너를 만들어 켠다")
    up_parser.add_argument("--accept-eula", action="store_true",
                           help="SQL Server Developer Edition 사용권에 동의한다")
    commands.add_parser("down", help="이 도구가 만든 컨테이너와 비밀번호 파일을 지운다")
    close_parser = commands.add_parser("close", help="SQL Server에서 마감하고 결과 CSV를 쓴다")
    verify_parser = commands.add_parser("verify", help="두 엔진의 결과 파일을 바이트로 견준다")
    for command in (close_parser, verify_parser):
        command.add_argument("dataset_dir", type=Path)
        command.add_argument("--with", dest="batches", type=Path, action="append", default=[],
                             help="함께 적재할 추가 배치 폴더(여러 번 줄 수 있다)")
    close_parser.add_argument("--out", type=Path,
                              help="결과 폴더. 이 폴더에 있던 snapshot_*.csv는 지우고 새로 쓴다")
    args = parser.parse_args(argv)

    try:
        if args.command == "up":
            if not args.accept_eula:
                parser.exit(1, EULA)
            print("컨테이너를 켠다. 처음이면 이미지(약 2GB)를 내려받느라 오래 걸린다", flush=True)
            up()
            print(f"SQL Server가 켜졌다({CONTAINER})")
        elif args.command == "down":
            print(f"{CONTAINER}를 지웠다" if down() else f"{CONTAINER}가 없다. 지울 것이 없다")
        elif args.command == "close":
            name = _run_name(args.dataset_dir, args.batches)
            out = args.out or ROOT / "var" / "sqlserver" / name
            seconds = close_dataset(args.dataset_dir, args.batches, out)
            with open(out / "close_summary.csv", encoding="utf-8", newline="") as f:
                closes = list(csv.DictReader(f))
            print(f"{name} 마감 {len(closes)}건 → {out}")
            print(_seconds_text(seconds))
            for row in closes:
                print(f"{row['close_id']:<22} {row['status']}  원천 {row['source_rows']:>7}"
                      f"  통과 {row['passed_rows']:>7}  격리 {row['quarantined_rows']:>5}"
                      f"  유지 {row['in_force']:>6}  납입 중 {row['paying']:>6}"
                      f"  {int(row['paying_premium_krw']):>14,}원")
        else:
            name = _run_name(args.dataset_dir, args.batches)
            differences = verify(args.dataset_dir, args.batches,
                                 tell=lambda line: print(line, flush=True))
            if differences:
                parser.exit(1, "".join(f"{line}\n" for line in differences))
            print(f"{name}: 두 엔진의 결과가 바이트까지 같다")
    # OSError: 결과 폴더에 쓸 수 없거나 디스크가 찼을 때
    except (ServerInputError, ServerUnavailable, ServerError, EngineStopped, OSError) as e:
        parser.exit(1, f"{_one_line(str(e))}\n")


if __name__ == "__main__":
    main()
