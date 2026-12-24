"""SQL Server의 적재·격리·마감이 SQLite 쪽(closing/)과 같은지 본다.

`CommandTests`는 서버 없이 돈다. 나머지는 컨테이너가 켜져 있을 때만 돌고, 꺼져 있으면 켜는
명령을 알리며 건너뛴다.
"""
import contextlib
import csv
import io
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import sqlserver
from closing.close import (EXITS, SAME_DAY_ORDER, _check_timestamps, run_closes,
                           write_results)
from closing.load import CLOSE_COLUMNS, META, RULES, SOURCES, InputError, connect, load

ROOT = Path(__file__).resolve().parents[1]
FIXED20 = ROOT / "data" / "fixed20"
B_ERR = ROOT / "data" / "errors" / "B-ERR"
B_HIST = ROOT / "data" / "errors" / "B-HIST"
COLUMNS = {s.table: s.columns + META for s in SOURCES}

FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
[ -n "$FAKE_DOCKER_ERROR" ] || { echo true; exit 0; }
echo "$FAKE_DOCKER_ERROR" >&2
exit 1
"""


class CommandTests(unittest.TestCase):
    """서버 없이 도는 시험. PATH에 가짜 docker만 두어 진짜 Docker를 부르지 않는다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name) / "bin"
        self.bin.mkdir()
        self.log = Path(tmp.name) / "docker.log"

    def fake_docker(self, error):
        """부른 명령을 적는 가짜 docker. error가 비어 있지 않으면 그 문구로 실패한다."""
        fake = self.bin / "docker"
        fake.write_text(FAKE_DOCKER, encoding="utf-8")
        fake.chmod(0o755)
        # /bin은 가짜 스크립트의 sh. 가짜 docker가 먼저다
        return {"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE_DOCKER_LOG": str(self.log),
                "FAKE_DOCKER_ERROR": error}

    def run_tool(self, *args, docker_error=None):
        env = {"PATH": str(self.bin)} if docker_error is None else self.fake_docker(docker_error)
        return subprocess.run([sys.executable, str(ROOT / "sqlserver.py"), *args],
                              env={**os.environ, **env}, capture_output=True, encoding="utf-8")

    def docker_calls(self):
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def assert_one_line_failure(self, result, *words):
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr.count("\n"), 1, result.stderr)
        for word in words:
            self.assertIn(word, result.stderr)

    def test_up_needs_accept_eula(self):
        result = self.run_tool("up", docker_error="불려서는 안 된다")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--accept-eula", result.stderr)
        self.assertIn("사용권", result.stderr)
        self.assertEqual(self.docker_calls(), [])

    def test_close_without_docker_command(self):
        self.assert_one_line_failure(self.run_tool("close", str(FIXED20)), "Docker", "설치")

    def test_close_without_docker_daemon(self):
        result = self.run_tool("close", str(FIXED20), docker_error=(
            "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."))
        self.assert_one_line_failure(result, "Docker", "켠")

    def test_close_without_container(self):
        result = self.run_tool("close", str(FIXED20),
                               docker_error="Error: No such object: actuary-warehouse-mssql")
        self.assert_one_line_failure(result, "python3 sqlserver.py up --accept-eula")

    def test_verify_without_container(self):
        result = self.run_tool("verify", str(FIXED20), docker_error="Error: No such object: x")
        self.assert_one_line_failure(result, "python3 sqlserver.py up --accept-eula")

    def test_compare_results_names_the_changed_file(self):
        files = {"a.csv": "x\n1\n2\n", "b.csv": "가\n", "c.csv": "c\n"}
        for changes, words in (
                ({}, []),
                ({"a.csv": "x\n1\n3\n"}, ["a.csv: 3번째 줄"]),
                ({"a.csv": "x\n1\n2"}, ["a.csv: 3번째 줄"]),           # 끝 줄바꿈만 다르다
                ({"a.csv": "x\n1\n2\n\n"}, ["a.csv: 4번째 줄"]),
                ({"b.csv": "나\n", "c.csv": ""}, ["b.csv: 1번째 줄", "c.csv: 1번째 줄"]),
                ({"b.csv": None}, ["b.csv: SQL Server 쪽에 없다"]),
                ({"d.csv": ""}, ["d.csv: SQLite 쪽에 없다"])):
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as tmp:
                folders = Path(tmp) / "sqlite", Path(tmp) / "sqlserver"
                for folder, contents in zip(folders, (files, {**files, **changes})):
                    folder.mkdir()
                    for name, text in contents.items():
                        if text is not None:
                            (folder / name).write_bytes(text.encode())
                found = sqlserver.compare_results(*folders)
                self.assertEqual(len(found), len(words), found)
                for line, word in zip(found, words):
                    self.assertTrue(line.startswith(word), line)

    def test_down_touches_only_its_own_container(self):
        # 진짜 비밀번호 파일을 지우지 않도록 이 프로세스 안에서 경로를 바꿔 부른다
        path = self.bin.parent / "mssql.env"
        path.touch()
        with (mock.patch.object(sqlserver, "ENV_FILE", path),
              mock.patch.dict(os.environ, self.fake_docker(""))):
            self.assertTrue(sqlserver.down())
        self.assertFalse(path.exists())
        calls = [call.split() for call in self.docker_calls()]
        self.assertEqual([call[0] for call in calls], ["inspect", "rm"])
        self.assertEqual({call[-1] for call in calls}, {"actuary-warehouse-mssql"})

    def test_password_file_is_private_and_kept_out_of_commands(self):
        path = self.bin.parent / "var" / "mssql.env"
        with mock.patch.object(sqlserver, "ENV_FILE", path):
            sqlserver._write_env_file()
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            text = path.read_text(encoding="utf-8")
            password = re.search(r"^MSSQL_SA_PASSWORD=(\S{20,})$", text, re.M).group(1)
            self.assertIn("MSSQL_PID=Developer\n", text)
            command = " ".join(sqlserver._run_command())
        self.assertNotIn(password, command)
        self.assertIn(f"--env-file {path}", command)
        self.assertIn("--memory 6g", command)
        self.assertTrue(command.endswith(
            "mcr.microsoft.com/mssql/server@sha256:"
            "aa8b3d8c1fcfbc2613c30c9f47df4cdb83cca7d1af3793809be23d9268dc8aff"))
        self.assertNotRegex(command, r"(^| )(-p|-P|--publish|-v|--volume|--mount)\b")


# 마감본과 증감 재생이 따로 적은 부활의 순서와 효과. 한쪽이나 양쪽을 틀리게 고칠 때 쓴다
SNAPSHOT_REINSTATEMENT = "('reinstatement', 3, 1)"
REPLAY_REINSTATEMENT = "('reinstatement', 3, 1,    'reinstatement')"


class SameDayOrderTests(unittest.TestCase):
    def test_snapshot_and_replay_copies_agree(self):
        """마감본과 증감 재생은 사건의 순서와 효과를 따로 적는다. 두 사본은 SQLite 쪽과도 같다."""
        sql = (sqlserver.SCRIPTS / "04_close.sql").read_text(encoding="utf-8")
        table = re.search(r"INSERT INTO calc\.event_types .*?;", sql, re.S)[0]
        replay = re.search(r"CREATE FUNCTION calc\.period_movements .*?\nGO\n", sql, re.S)[0]
        expected = [(kind, str(i), "0" if kind in EXITS else
                     "1" if kind in ("issue", "reinstatement") else "NULL")
                    for i, kind in enumerate(SAME_DAY_ORDER)]
        for name, text in (("마감본", table), ("재생", replay)):
            with self.subTest(copy=name):
                self.assertEqual(re.findall(r"\('(\w+)',\s*(\d+),\s*(0|1|NULL)\b", text), expected)
        self.assertNotRegex(replay, r"(FROM|JOIN) calc\.event_types")


# ---------------------------------------------------------------- 두 엔진의 결과
LOGS = {"resends": ("source_table", "row_key", "load_batch_id", "loaded_at"),
        "quarantine": ("source_table", "row_key", "load_batch_id", "loaded_at", "rule", "reason",
                       "raw_json")}
databases = set()       # 시험이 만든 데이터베이스. 끝에 한꺼번에 지운다
USER_PREFIX = sqlserver.DATABASE_PREFIX
LOG_IDS = {"resends": ("rowid", "resend_id"), "quarantine": ("quarantine_id", "quarantine_id")}


def read_source(folder, table):
    with open(folder / f"{table}.csv", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_source(folder, table, rows, **options):
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / f"{table}.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, COLUMNS[table], **{"lineterminator": "\n", **options})
        writer.writeheader()
        writer.writerows(rows)


def event(event_id, policy_id, event_type, event_date, loaded_at="2025-07-02T12:00:00+09:00",
          **changes):
    return {"event_id": event_id, "policy_id": policy_id, "event_type": event_type,
            "event_date": event_date, "loaded_at": loaded_at, "cause": "",
            "as_of_date": loaded_at[:10], "source_system": "PAS", "load_batch_id": "TEST",
            "created_at": loaded_at, "data_version": "TEST-v1", **changes}


def sqlite_state(dataset, batches=()):
    """테이블마다 통과한 행(정렬), 재전송·격리 기록(기록 순서). 적재가 멈추면 None."""
    db = connect()
    try:
        # 적재 시각 형식은 마감이 적재 바로 뒤에 본다. SQL Server 쪽은 적재가 함께 본다
        load(db, dataset, batches)
        _check_timestamps(db)
        state = {t: sorted(db.execute(f"SELECT {', '.join(c)} FROM {t}"), key=repr)
                 for t, c in {**COLUMNS, "closes": CLOSE_COLUMNS}.items()}
        for table, columns in LOGS.items():
            state[table] = db.execute(f"SELECT {', '.join(columns)} FROM {table}"
                                      f" ORDER BY {LOG_IDS[table][0]}").fetchall()
        return state
    except InputError:
        return None
    finally:
        db.close()


def server_state(dataset, batches=()):
    """sqlite_state와 같은 모양. 적재가 멈추면 상태 대신 멈춘 까닭(ServerInputError)."""
    try:
        database = sqlserver.load_dataset(dataset, batches)
    except sqlserver.ServerInputError as e:
        return e
    databases.add(database)
    parts = [f"CONCAT(N'', (SELECT {', '.join(c)} FROM clean.{t}"
             f" FOR JSON PATH, INCLUDE_NULL_VALUES)) AS {t}"
             for t, c in {**COLUMNS, "closes": CLOSE_COLUMNS}.items()]
    parts += [f"CONCAT(N'', (SELECT {', '.join(c)} FROM clean.{t} ORDER BY {LOG_IDS[t][1]}"
              f" FOR JSON PATH, INCLUDE_NULL_VALUES)) AS {t}"
              for t, c in LOGS.items()]
    sql = f"SELECT {', '.join(parts)}".replace("rule,", "rule_name,")
    tables = [[tuple(row.values()) for row in json.loads(text or "[]")]
              for text in sqlserver.query(database, sql)[0]]
    state = dict(zip([*COLUMNS, "closes", *LOGS], tables))
    return {t: rows if t in LOGS else sorted(rows, key=repr) for t, rows in state.items()}


# ---------------------------------------------------------------- 두 엔진의 마감 결과
def read_results(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def sqlite_results(dataset, batches, out):
    """결과 파일마다 바이트. 마감이 멈추면 그 까닭(ValueError)."""
    try:
        write_results(run_closes(dataset, batches), out)
    except ValueError as e:
        return e
    return read_results(out)


def server_results(dataset, batches, out):
    """sqlite_results와 같은 모양. 멈추면 ServerInputError나 ServerError."""
    databases.add(sqlserver._database_name(dataset, batches))
    try:
        sqlserver.close_dataset(dataset, batches, out)
    except (sqlserver.ServerInputError, sqlserver.ServerError) as e:
        return e
    return read_results(out)


# ---------------------------------------------------------------- 무작위 오류
TYPES = ("lapse", "reinstatement", "surrender", "death", "maturity", "premium", "paid_up", "issue",
         "")
TYPE_WEIGHTS = (6, 6, 2, 1, 1, 5, 2, 1, 1)
DATES = ("2014-01-01", "2024-12-20", "2025-04-01", "2025-04-02", "2025-04-03", "2025-05-01",
         "2025-05-02", "2025-06-29", "2025-06-30")
LOADED = ("2025-04-02T07:00:00+09:00", "2025-06-30T07:00:00+09:00", "2025-07-01T07:00:00+09:00",
          "2025-07-02T07:00:00+09:00")


def random_events(rng, policies, size, prefix):
    """policies의 계약에 사건을 섞어 만든다. 사건 번호는 적은 수의 후보에서 골라 자주 겹친다."""
    ids = [f"{prefix}{i}" for i in range(size)]
    return [event(rng.choice(ids), rng.choice(policies), rng.choices(TYPES, TYPE_WEIGHTS)[0],
                  rng.choice(DATES), rng.choices(LOADED, (1, 2, 3, 3))[0])
            for _ in range(size)]


def random_batch(rng, folder):
    """fixed20에 붙일 작은 오류 배치. 셋에 하나쯤은 규칙이 모르는 잘못된 값도 한 칸 넣는다."""
    contracts, events = read_source(FIXED20, "contracts"), read_source(FIXED20, "events")
    known = rng.sample([c["policy_id"] for c in contracts], 3)
    rows = random_events(rng, known, rng.randint(8, 20), "X")
    for row in rng.sample(rows, 3):
        change = rng.choice(("앞자리 0", "기존 번호", "빈 번호", "그대로"))
        if change == "앞자리 0":
            row["policy_id"] = row["policy_id"].lstrip("0")
        elif change == "기존 번호":
            row["event_id"] = rng.choice(events)["event_id"]
        elif change == "빈 번호":
            row.update(event_id="", event_type="")      # 규칙에 걸리지 않으면 멈춘다
    if rng.random() < 0.35:
        column, value = rng.choice((("event_type", "cancel"), ("event_type", "premium "),
                                    ("event_date", "2025-06-31"), ("event_date", "2025-04-01 "),
                                    ("cause", "unknown"), ("source_system", "")))
        rng.choice(rows)[column] = value
    write_source(folder, "events", rows)

    resent = []
    for row in rng.sample(contracts, 4):
        change = rng.choice(({}, {"channel": "changed"}, {"sum_insured_krw": "0"},
                             {"sum_insured_krw": f"00{row['sum_insured_krw']}"}))
        resent.append({**row, "load_batch_id": "TEST", "created_at": rng.choice(LOADED), **change})
    write_source(folder, "contracts", resent)
    write_source(folder, "coverages", rng.sample(read_source(FIXED20, "coverages"), 2))
    ids = sorted({r["event_id"] for r in rows if r["event_id"]})
    write_source(folder, "transactions", [
        {"event_id": i, "item": "premium", "amount_krw": "1000",
         **{m: rows[0][m] for m in META[:-1]}, "data_version": "TEST-v1"} for i in ids * 2])


def random_worlds(rng, folder, worlds):
    """서로 이어지지 않는 작은 세계 worlds개를 데이터셋 하나에 담는다.

    세계마다 계약 2~4건이 사건 번호를 나눠 쓴다. 한 번 적재해서 많은 경우를 견주기 위해서다.
    """
    shutil.copytree(FIXED20, folder)
    contracts, events = read_source(FIXED20, "contracts"), read_source(FIXED20, "events")
    coverages = read_source(FIXED20, "coverages")
    for w in range(worlds):
        policies = [f"W{w:05}-{i}" for i in range(rng.randint(2, 4))]
        for policy_id in policies:
            contracts.append({**contracts[0], "policy_id": policy_id,
                              "issue_date": rng.choice(("2020-01-01", "2025-04-02"))})
            coverages.append({**coverages[0], "policy_id": policy_id})
        events += random_events(rng, policies, rng.randint(4, 24), f"W{w:05}-E")
    rng.shuffle(events)
    for table, rows in (("contracts", contracts), ("coverages", coverages), ("events", events)):
        write_source(folder, table, rows)


def random_histories(rng, folder, size):
    """가입 사건이 있는 계약 size건의 무작위 이력. 두 엔진이 모두 끝까지 마감할 수 있다.

    사건일을 평가일 둘레의 몇 날에서 골라 같은 날 사건이 자주 겹치고, 적재 시각은 마감 시각의
    앞, 같은 때, 뒤에 고루 놓인다. 가입이 가장 늦게 적재되는 계약도 있다.
    """
    shutil.copytree(FIXED20, folder)
    contracts, coverages = read_source(FIXED20, "contracts"), read_source(FIXED20, "coverages")
    events = read_source(FIXED20, "events")
    days = ("2024-12-30", "2024-12-31", "2025-01-01", "2025-02-10", "2025-03-30", "2025-03-31",
            "2025-04-01", "2025-05-10", "2025-06-29", "2025-06-30", "2025-07-01")
    cutoffs = [row["cutoff_at"] for row in read_closes(FIXED20)]
    loads = [day + at for day in days for at in ("T07:00:00+09:00", "T23:00:00+09:00")]
    loads += cutoffs * 3 + [c.replace("18:00:00", "18:00:01") for c in cutoffs]
    kinds = ("lapse", "reinstatement", "surrender", "death", "maturity", "premium", "paid_up")
    for n in range(size):
        policy_id, issued = f"H{n:05}", rng.choice(days[:-3])
        contracts.append({**contracts[0], "policy_id": policy_id, "issue_date": issued,
                          "monthly_premium_krw": str(1000 + 7 * n)})
        coverages.append({**coverages[0], "policy_id": policy_id})
        history = [("issue", issued)]
        history += [(kind, rng.choice([d for d in days if d >= issued]))
                    for kind in rng.choices(kinds, (8, 8, 1, 1, 1, 2, 3), k=rng.randint(0, 9))]
        rng.shuffle(history)
        # 실효가 먼저 적재되어야 부활이 규칙을 지난다. 넷 가운데 셋은 일어난 순서로 적재한다
        if rng.random() < 0.75:
            history.sort(key=lambda h: (h[1], h[0] != "issue", h[0] == "reinstatement"))
        times = sorted(rng.choices(loads, k=len(history)))
        for i, ((kind, day), loaded_at) in enumerate(zip(history, times)):
            events.append(event(f"{policy_id}-{rng.randint(0, 9)}{i}", policy_id, kind, day,
                                max(loaded_at, f"{day}T07:00:00+09:00")))
    rng.shuffle(events)
    for table, rows in (("contracts", contracts), ("coverages", coverages), ("events", events)):
        write_source(folder, table, rows)


def read_closes(folder):
    with open(folder / "closes.csv", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_closes(folder, rows):
    """rows는 (close_id, as_of_date, close_type, cutoff_at)나 거기에 observation_start를 더한 것."""
    with open(folder / "closes.csv", "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(CLOSE_COLUMNS)
        for close_id, as_of, kind, cutoff, *start in rows:
            writer.writerow([close_id, as_of, kind, cutoff, f"v-{close_id}",
                             *(start or ["2024-10-01"])])


@unittest.skipUnless(sqlserver.is_up(), f"SQL Server가 꺼져 있다. 켜는 명령: {sqlserver.UP}")
class ServerTests(unittest.TestCase):
    maxDiff = 4000

    @classmethod
    def setUpClass(cls):
        # 사용자가 같은 데이터셋으로 만든 데이터베이스를 다시 만들거나 지우지 않는다
        patch = mock.patch.object(sqlserver, "DATABASE_PREFIX", f"{USER_PREFIX}_test")
        patch.start()
        cls.addClassCleanup(patch.stop)

    @classmethod
    def tearDownClass(cls):
        assert all(name.startswith(f"{USER_PREFIX}_test_") for name in databases), databases
        sqlserver._run("master", "".join(map(sqlserver._drop_sql, databases)))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def dataset(self):
        """고정 20건의 새 사본. 폴더 이름이 달라 여러 벌을 함께 적재할 수 있다."""
        self.copies = getattr(self, "copies", 0) + 1
        return Path(shutil.copytree(FIXED20, self.tmp / f"copy{self.copies}"))

    def compare(self, inputs):
        """이름마다 (데이터셋, 배치들)을 두 엔진에 넣은 결과. 서버 쪽은 여섯 개씩 함께 적재한다."""
        with ThreadPoolExecutor(6) as pool:
            server = {name: pool.submit(server_state, *given) for name, given in inputs.items()}
            return {name: (sqlite_state(*given), server[name].result())
                    for name, given in inputs.items()}

    def assert_agree(self, expected, actual):
        if expected is None:
            self.assertIsInstance(actual, sqlserver.ServerInputError, "SQLite만 멈췄다")
            return
        self.assertIsInstance(actual, dict, "SQL Server만 멈췄다")
        for table in expected:
            self.assertEqual(expected[table], actual[table], table)

    def assert_same(self, dataset, batches=()):
        expected = sqlite_state(dataset, batches)
        self.assertIsNotNone(expected, "SQLite가 멈췄다")
        self.assert_agree(expected, server_state(dataset, batches))
        return expected

    def assert_all_stop(self, inputs, words):
        """두 엔진이 모두 멈추고, SQL Server의 문구에 words가 있다(다른 까닭으로 멈춘 것이 아니다)."""
        for name, (expected, actual) in self.compare(inputs).items():
            with self.subTest(case=name):
                self.assertIsNone(expected, "SQLite가 멈추지 않았다")
                self.assertIsInstance(actual, sqlserver.ServerInputError)
                for word in words[name]:
                    self.assertIn(word, str(actual))

    # ------------------------------------------------------------ 규칙과 격리
    def test_rules_match_registry(self):
        database = sqlserver.load_dataset(FIXED20)
        databases.add(database)
        rows = sqlserver.query(database, "SELECT rule_name, source_table, reason FROM clean.rules"
                                         " ORDER BY rule_no")
        self.assertEqual(rows, [[r.name, r.table, r.reason] for r in RULES])

    def test_same_quarantine(self):
        held = {(): 0, (B_ERR,): 33, (B_HIST,): 8, (B_ERR, B_HIST): 41}
        for batches, states in self.compare({b: (FIXED20, b) for b in held}).items():
            with self.subTest(batches=[b.name for b in batches]):
                self.assert_agree(*states)
                self.assertEqual(len(states[0]["quarantine"]), held[batches])

    def test_children_of_quarantined_rows_pass(self):
        dataset = self.dataset()
        contracts, events = read_source(dataset, "contracts"), read_source(dataset, "events")
        next(r for r in contracts if r["policy_id"] == "000000000014")["sum_insured_krw"] = "0"
        next(r for r in events if r["event_id"] == "000000000010-0003")["event_type"] = ""
        write_source(dataset, "contracts", contracts)
        write_source(dataset, "events", events)
        state = self.assert_same(dataset)
        self.assertEqual([(r[1], r[4]) for r in state["quarantine"]],
                         [("000000000014", "zero_sum_insured"),
                          ("000000000014-0001", "unknown_policy_id"),
                          ("000000000010-0003", "missing_event_type")])
        self.assertEqual((len(state["coverages"]), len(state["transactions"])), (21, 4))

    def test_linked_quarantine_counterexample(self):
        p, q = "000000000014", "000000000019"
        batch = self.tmp / "linked"
        write_source(batch, "events", [
            event("L", p, "lapse", "2025-06-10", "2025-06-09T07:00:00+09:00"),
            event("X", p, "reinstatement", "2025-06-20", "2025-06-21T07:00:00+09:00"),
            event("X", q, "premium", "2025-06-22", "2025-06-23T07:00:00+09:00")])
        state = self.assert_same(FIXED20, [batch])
        self.assertEqual([(r[1], r[4]) for r in state["quarantine"]],
                         [("L", "loaded_before_event"), ("X", "reinstatement_without_lapse")])
        self.assertIn(("X", q), [row[:2] for row in state["events"]])

    def test_random_error_batches_agree(self):
        rng = random.Random(990101)
        inputs = {}
        for number in range(40):
            batch = self.tmp / f"random{number}"
            random_batch(rng, batch)
            inputs[number] = (FIXED20, [batch])
        rules, stopped = Counter(), 0
        for number, (expected, actual) in self.compare(inputs).items():
            with self.subTest(batch=number):
                self.assert_agree(expected, actual)
            if expected is None:
                stopped += 1
            else:
                rules.update(row[4] for row in expected["quarantine"])
        self.assertEqual(set(rules), {r.name for r in RULES})
        self.assertGreaterEqual(len(inputs) - stopped, 30)
        self.assertGreater(stopped, 0)

    def test_random_worlds_agree(self):
        worlds = self.tmp / "worlds"
        random_worlds(random.Random(990102), worlds, 1500)
        expected = sqlite_state(worlds)
        self.assertEqual({r[4] for r in expected["quarantine"]},
                         {r.name for r in RULES if r.table == "events"} - {"unknown_policy_id"})
        self.assertTrue(expected == server_state(worlds), "두 엔진의 결과가 다르다")

        # 일부러 틀리게 고친 격리는 이 데이터에서 다른 결과를 내야 한다
        original = (sqlserver.SCRIPTS / "03_quarantine.sql").read_text(encoding="utf-8")
        for name, wrong in (
                ("위반 행을 한꺼번에 격리", re.sub(
                    r"-- \(2\).*?(?=-- \(3\))",
                    "UPDATE w SET rule_name = v.rule_name, passed = 0 FROM clean.event_work AS w"
                    " JOIN #violation AS v ON v.seq = w.seq;\n", original, flags=re.S)),
                ("사건 번호로 이어진 계약을 묶지 않음", original.replace(
                    "INTO #link", "INTO #link_all").replace(
                    "-- (2나)", "SELECT * INTO #link FROM #link_all WHERE 1 = 0;\n-- (2나)"))):
            with self.subTest(wrong=name):
                self.assertNotEqual(wrong, original)
                scripts = self.tmp / name
                shutil.copytree(sqlserver.SCRIPTS, scripts)
                (scripts / "03_quarantine.sql").write_text(wrong, encoding="utf-8")
                with mock.patch.object(sqlserver, "SCRIPTS", scripts):
                    actual = server_state(worlds)
                self.assertIsInstance(actual, dict)
                self.assertFalse(expected == actual, "틀린 방법을 찾아내지 못했다")

    # ------------------------------------------------------------ 마감
    def close_both(self, inputs):
        """이름마다 (데이터셋, 배치들)을 두 엔진으로 마감한 결과. 서버 쪽은 여섯 개씩 함께 돌린다."""
        out = Path(tempfile.mkdtemp(dir=self.tmp))
        with ThreadPoolExecutor(6) as pool:
            server = {name: pool.submit(server_results, *given, out / f"server{i}")
                      for i, (name, given) in enumerate(inputs.items())}
            return {name: (sqlite_results(*given, out / f"sqlite{i}"), server[name].result())
                    for i, (name, given) in enumerate(inputs.items())}

    def assert_files_equal(self, expected, actual):
        self.assertIsInstance(expected, dict, expected)
        self.assertIsInstance(actual, dict, actual)
        self.assertEqual(sorted(expected), sorted(actual))
        for name in expected:
            self.assertTrue(expected[name] == actual[name], f"{name}의 바이트가 다르다")

    def closed(self, dataset=FIXED20, batches=()):
        """SQL Server에서 마감하고 (데이터베이스, 결과 폴더)를 돌려준다."""
        out = Path(tempfile.mkdtemp(dir=self.tmp))
        database = sqlserver._database_name(dataset, batches)
        databases.add(database)
        sqlserver.close_dataset(dataset, batches, out)
        return database, out

    def wrong_close(self, name, *changes):
        """04_close.sql에서 (고칠 글, 바꿀 글)을 모두 바꾼 스크립트 폴더를 쓰게 한다."""
        text = (sqlserver.SCRIPTS / "04_close.sql").read_text(encoding="utf-8")
        for old, new in changes:
            self.assertIn(old, text)
            text = text.replace(old, new)
        scripts = self.tmp / name
        shutil.copytree(sqlserver.SCRIPTS, scripts)
        (scripts / "04_close.sql").write_text(text, encoding="utf-8")
        return mock.patch.object(sqlserver, "SCRIPTS", scripts)

    def test_results_are_byte_identical(self):
        inputs = {"fixed20": (FIXED20, ()), "+B-ERR": (FIXED20, [B_ERR]),
                  "+B-HIST": (FIXED20, [B_HIST]), "dev100": (ROOT / "data" / "dev100", ())}
        for name, (expected, actual) in self.close_both(inputs).items():
            with self.subTest(dataset=name):
                self.assert_files_equal(expected, actual)
                self.assertEqual(len(actual), 5 + len(read_closes(inputs[name][0])))

    def test_fixed20_hand_calculated_values(self):
        """docs/fixed20-expected.md의 손계산값. SQLite를 부르지 않는다."""
        database, _ = self.closed()
        members = {"2024-12-31": "ADEHIJKLMNOPRS", "2025-03-31": "ABEFLMNORS"}
        ids = {**{c: c for c in "ABC"},
               **{c: f"{n:012}" for n, c in enumerate("DEFGHIJKLMNOPQRST", start=4)}}
        for close_id, letters, paying, premium in (
                ("2024-12-31-initial", members["2024-12-31"], 14, 226500),
                ("2024-12-31-reclose", members["2024-12-31"], 14, 226500),
                ("2025-03-31-initial", members["2025-03-31"], 10, 170400),
                ("2025-03-31-reclose", members["2025-03-31"], 10, 170400),
                ("2025-06-30-initial", "ABCEFGJLNRS", 10, 170400),
                ("2025-06-30-reclose", "ACEFGJNQRS", 9, 137800)):
            with self.subTest(close=close_id):
                rows = sqlserver.query(database, f"""
                    SELECT c.policy_id, s.paying, s.monthly_premium_krw
                    FROM calc.snapshots AS s JOIN calc.closes AS k ON k.close_no = s.close_no
                    JOIN clean.contracts AS c ON c.seq = s.contract_seq
                    WHERE k.close_id = '{close_id}' AND s.in_force = 1""")
                self.assertEqual({r[0] for r in rows}, {ids[c] for c in letters})
                self.assertEqual(sum(r[1] == "True" for r in rows), paying)
                self.assertEqual(sum(int(r[2]) for r in rows), premium)

        movements = ("opening", "prior_correction", "new", "reinstatement", "surrender", "lapse",
                     "death", "maturity", "paid_up", "closing")
        first_quarter = ((14, 226500), (0, 0), (2, 35900), (0, 0), (2, 31000), (2, 27000),
                         (1, 16000), (1, 0), (0, 18000), (10, 170400))
        for close_id, expected in {
                "2025-03-31-initial": first_quarter, "2025-03-31-reclose": first_quarter,
                "2025-06-30-initial": ((10, 170400), (-1, -19000), (2, 42000), (1, 13000),
                                       (1, 11000), (0, 0), (0, 0), (0, 0), (0, 25000),
                                       (11, 170400)),
                "2025-06-30-reclose": ((10, 170400), (-1, -19000), (3, 50400), (1, 13000),
                                       (2, 31000), (0, 0), (1, 21000), (0, 0), (0, 25000),
                                       (10, 137800))}.items():
            with self.subTest(rollforward=close_id):
                rows = sqlserver.query(database, "SELECT movement, [count], premium_krw"
                                                 " FROM report.rollforward"
                                                 f" WHERE close_id = '{close_id}' ORDER BY row_no")
                self.assertEqual([(m, int(n), int(float(p))) for m, n, p in rows],
                                 [(m, *v) for m, v in zip(movements, expected)])
        self.assertEqual(
            sqlserver.query(database, "SELECT policy_id, initial_in_force, reclose_in_force,"
                                      " initial_premium, reclose_premium, cause_event_ids"
                                      " FROM report.reclose_diff ORDER BY row_no"),
            [[pid, before, after, old, new, f"{pid}-{number}"]
             for pid, before, after, old, new, number in sorted([
                 (ids["B"], "True", "False", "20000", "0", "0002"),
                 (ids["L"], "True", "False", "21000", "0", "0002"),
                 (ids["Q"], "False", "True", "0", "8400", "0001")])])

    def test_random_histories_close_the_same(self):
        rng = random.Random(990201)
        inputs = {}
        for number in range(10):
            batch = self.tmp / f"batch{number}"
            random_batch(rng, batch)
            inputs[number] = (FIXED20, [batch])
        histories = self.tmp / "histories"
        random_histories(rng, histories, 1500)
        inputs["histories"] = (histories, ())
        closed = 0
        for name, (expected, actual) in self.close_both(inputs).items():
            with self.subTest(name=name):
                if isinstance(expected, dict):
                    closed += 1
                    self.assert_files_equal(expected, actual)
                else:
                    self.assertIsInstance(actual, (sqlserver.ServerInputError,
                                                   sqlserver.ServerError))
        self.assertGreaterEqual(closed, 6)

        # 모든 증감 항목, 두 방향의 정정과 재마감 차이가 나와야 시험이 된다
        expected = sqlite_results(histories, (), self.tmp / "again")
        rows = list(csv.DictReader(io.StringIO(expected["rollforward.csv"].decode())))
        self.assertTrue(all(any(int(r["count"]) or int(r["premium_krw"]) for r in rows
                                if r["movement"] == m) for m in {r["movement"] for r in rows}))
        diffs = list(csv.DictReader(io.StringIO(expected["reclose_diff.csv"].decode())))
        self.assertEqual({(r["initial_in_force"], r["reclose_in_force"]) for r in diffs},
                         {("0", "1"), ("1", "0"), ("1", "1")})
        self.assertTrue(any(";" in r["cause_event_ids"] for r in diffs))

        # 일부러 틀리게 고친 마감은 이 데이터에서 드러나야 한다
        for name, stops, old, new in (
                ("유지 중인 계약의 부활도 센다", True, "WHERE r.sets_in_force <> r.in_force_before",
                 "WHERE r.sets_in_force <> r.in_force_before OR r.event_type = 'reinstatement'"),
                ("끝난 계약의 종료도 센다", True, "WHERE r.sets_in_force <> r.in_force_before",
                 "WHERE r.sets_in_force <> r.in_force_before OR r.sets_in_force = 0"),
                ("납입완료 뒤에도 보험료를 뺀다", True, "IIF(r.paid_up_before = 1, 0, ",
                 "IIF(1 = 0, 0, "),
                ("마감 시각과 같으면 뺀다", True, "loaded_at <= @cutoff", "loaded_at < @cutoff"),
                ("차이의 원인에 보험료 납입을 뺀다", False,
                 "WHERE e.event_date <= @as_of AND e.loaded_at > @initial_cutoff",
                 "WHERE e.event_type <> 'premium' AND e.event_date <= @as_of"
                 " AND e.loaded_at > @initial_cutoff")):
            with self.subTest(wrong=name), self.wrong_close(name, (old, new)):
                actual = server_results(histories, (), self.tmp / f"out-{name}")
                if stops:
                    self.assertIsInstance(actual, sqlserver.ServerError)
                    self.assertIn("증감이 맞지 않는다", str(actual))
                else:
                    self.assertIsInstance(actual, dict, actual)
                    self.assertNotEqual(expected, actual)

    def test_one_wrong_copy_unbalances_the_rollforward(self):
        """부활의 순서나 효과를 한쪽 사본만 틀리면 SQLite와 견주지 않아도 마감이 멈춘다."""
        # 6/10 실효가 먼저 적재되고 6/1 실효가 늦게 와서, 같은 날 부활과 실효가 모두 규칙을 지난다
        pid, batch = "000000000014", self.tmp / "same-day"
        write_source(batch, "events", [
            event("S1", pid, "lapse", "2025-06-10", "2025-06-11T07:00:00+09:00"),
            event("S2", pid, "lapse", "2025-06-01", "2025-06-12T07:00:00+09:00"),
            event("S3", pid, "reinstatement", "2025-06-10", "2025-06-13T07:00:00+09:00")])
        given = FIXED20, [batch]
        expected, actual = self.close_both({"given": given})["given"]
        self.assert_files_equal(expected, actual)
        self.assertEqual(actual["quarantine.csv"].count(b"\n"), 1, "격리되어 시험이 되지 않는다")

        for mistake, order, effect in (("부활이 계약을 되살리지 않음", 3, 0),
                                       ("부활을 같은 날 실효 뒤에 적용", 9, 1)):
            snapshot = (SNAPSHOT_REINSTATEMENT, f"('reinstatement', {order}, {effect})")
            replay = (REPLAY_REINSTATEMENT,
                      f"('reinstatement', {order}, {effect}, 'reinstatement')")
            for side, changes in (("마감본", [snapshot]), ("재생", [replay])):
                with (self.subTest(mistake=mistake, side=side),
                      self.wrong_close(f"{mistake}-{side}", *changes)):
                    actual = server_results(*given, self.tmp / f"out-{mistake}-{side}")
                    self.assertIsInstance(actual, sqlserver.ServerError)
                    self.assertIn("증감이 맞지 않는다", str(actual))
            # 양쪽을 똑같이 틀리면 증감은 맞는다. 그런 잘못은 SQLite 결과와 견주어야 드러난다
            with (self.subTest(mistake=mistake, side="양쪽"),
                  self.wrong_close(f"{mistake}-양쪽", snapshot, replay)):
                actual = server_results(*given, self.tmp / f"out-{mistake}-양쪽")
                self.assertIsInstance(actual, dict, actual)
                self.assertNotEqual(expected, actual)

    def test_close_lists_agree(self):
        """마감 목록의 모양에 따라 기초와 비교 대상이 달라진다."""
        def at(day, clock="18:00:00", offset="+09:00"):
            return f"2025-{day}T{clock}{offset}"

        q1, q2 = "2025-03-31", "2025-06-30"
        closes = {
            "1차 하나": [("a", q2, "initial", at("07-01"))],
            "재마감 하나": [("a", q2, "reclose", at("07-03"))],
            "종류가 다른 앞 마감": [("a", q1, "initial", at("04-01")), ("b", q2, "reclose", at("07-03"))],
            "재마감이 없는 두 1차": [("b", q2, "initial", at("07-01")), ("a", q2, "initial", at("07-02"))],
            "기초 후보가 둘": [("a", q1, "initial", at("04-01")), ("b", q1, "initial", at("04-11")),
                         ("c", q2, "initial", at("07-01"))],
            "기초 후보의 시각이 같음": [("b", q1, "initial", at("04-11")),
                              ("a", q1, "initial", at("04-11", "09:00:00", "+00:00")),
                              ("c", q2, "initial", at("07-01")), ("d", q2, "reclose", at("07-03"))],
            "시간대가 섞여 글자 순서와 시각 순서가 다름": [
                ("a", q1, "reclose", at("04-02", "00:00:00", "-12:00")),
                ("b", q1, "reclose", at("04-02", "01:00:00", "+14:00")),
                ("c", q2, "reclose", at("07-02", "23:00:00", "-12:00")),
                ("d", q2, "reclose", at("07-03", "00:00:00", "+14:00"))],
            "직전 마감이 더 늦게 끊김": [
                ("a", q1, "initial", at("07-03")), ("b", q2, "initial", at("04-02"))],
            "재마감이 1차보다 먼저 끊김": [
                ("a", q2, "initial", at("07-03")), ("b", q2, "reclose", at("07-01"))],
            "가입 전의 빈 마감": [("a", "2010-01-01", "initial", at("07-01")),
                           ("b", q2, "initial", at("07-01")),
                           ("c", "2010-01-01", "reclose", at("07-03"))],
            "글자 순서의 번호": [("Z", q1, "initial", at("04-01")), ("가 ", q2, "initial", at("07-01")),
                          ("a", q1, "reclose", at("04-03")), ('b,"', q2, "reclose", at("07-03"))]}
        stops = {
            "재마감이 있는 두 1차": [("a", q2, "initial", at("07-01")), ("b", q2, "initial", at("07-02")),
                            ("c", q2, "reclose", at("07-03"))],
            "관찰 시작일이 둘": [("a", q1, "initial", at("04-01"), "2024-10-01"),
                          ("b", q2, "initial", at("07-01"), "2024-11-01")]}
        inputs = {}
        for name, rows in {**closes, **stops}.items():
            inputs[name] = (self.dataset(), ())
            write_closes(inputs[name][0], rows)
        for name, (expected, actual) in self.close_both(inputs).items():
            with self.subTest(closes=name):
                if name in closes:
                    self.assert_files_equal(expected, actual)
                else:
                    self.assertIsInstance(expected, InputError)
                    self.assertIsInstance(actual, sqlserver.ServerInputError)

    def test_odd_values_are_written_alike(self):
        """따옴표, 쉼표, 줄바꿈, 끝 빈칸, 아주 긴 원인 목록, bigint를 넘는 합계."""
        dataset = self.dataset()
        odd = '한글 😀 "따옴표", 쉼표\n줄\r끝\\\x1f;'
        tables = {t: read_source(dataset, t) for t in ("contracts", "coverages", "events")}
        for row in (*tables["contracts"], *tables["coverages"]):
            if row["policy_id"] == "000000000014":
                row["policy_id"] = odd
        for policy_id in (odd + " ", "Z", "a", "가", "😀"):
            tables["contracts"].append({**tables["contracts"][0], "policy_id": policy_id,
                                        "issue_date": "2025-06-01", "channel": odd,
                                        "monthly_premium_krw": "9223372036854775807"})
            tables["coverages"].append({**tables["coverages"][0], "policy_id": policy_id})
            tables["events"].append(event(f"{policy_id}-1", policy_id, "issue", "2025-06-01"))
        for row in tables["events"]:
            if row["policy_id"] == "000000000014":
                row["policy_id"] = odd
        tables["events"].append(event(f"{odd}-9", odd, "surrender", "2025-06-02"))
        tables["events"] += [event(f"가{n:03}{'나' * 100}", odd, "premium", "2025-06-01")
                             for n in range(120)]
        tables["events"].append(event(odd, "없음", odd, odd))
        for table, rows in tables.items():
            write_source(dataset, table, rows)
        expected, actual = self.close_both({"odd": (dataset, ())})["odd"]
        self.assert_files_equal(expected, actual)
        with open(self.tmp / "diff.csv", "wb+") as f:
            f.write(actual["reclose_diff.csv"])
        with open(self.tmp / "diff.csv", encoding="utf-8", newline="") as f:
            causes = {r["policy_id"]: r["cause_event_ids"] for r in csv.DictReader(f)}
        self.assertGreater(len(causes[odd].encode()), 30000)
        # 재마감: 손계산값 137,800원에서 해약한 N의 17,900원이 빠지고 새 계약 다섯이 더해진다
        total = 137800 - 17900 + 5 * 9223372036854775807
        self.assertIn(f",{total}\n".encode(), actual["close_summary.csv"])
        self.assertIn(b"-19000", actual["rollforward.csv"])

    def test_rejected_close_list_leaves_no_plan(self):
        # 멈춘 뒤 다시 불러도 비교 대상을 찾지 못한 목록으로 마감하지 않는다
        database = sqlserver.load_dataset(FIXED20)
        databases.add(database)
        sqlserver._run(database, sqlserver._scripts(sqlserver.CLOSE_SCRIPTS)
                       + "UPDATE clean.closes SET as_of_date = '2025-06-30' WHERE seq = 1;")
        for _ in range(2):
            with self.assertRaisesRegex(sqlserver.ServerInputError, "1차 마감이 둘 이상"):
                sqlserver._run(database, "EXEC calc.run_closes;")
        self.assertEqual(sqlserver.query(database, "SELECT close_no FROM calc.closes"), [])

    def test_snapshot_is_not_rebuilt(self):
        database, _ = self.closed()
        tables = ("closes", "snapshots", "rollforward", "reclose_diff")

        def stored():
            return [sqlserver.query(database, f"SELECT * FROM calc.{t}") for t in tables]

        before = stored()
        # 이미 마감한 평가일의 A 계약을 끝내는 사건이 마감 시각 전에 적재된 것처럼 들어온다
        sqlserver._run(database, """
            INSERT INTO clean.events
            SELECT 1000, contract_seq, 'NEW', policy_id, 'surrender', '2024-12-01',
                   '2024-12-02T07:00:00+09:00', NULL, as_of_date, source_system, load_batch_id,
                   created_at, data_version
            FROM clean.events WHERE seq = (
                SELECT MIN(e.seq) FROM clean.events AS e JOIN calc.snapshots AS s
                    ON s.contract_seq = e.contract_seq AND s.close_no = 6 AND s.in_force = 1);""")
        changed = sqlserver.query(database, """
            SELECT s.contract_seq FROM calc.snapshots AS s JOIN calc.closes AS c
                ON c.close_no = s.close_no
            CROSS APPLY calc.status(c.as_of_date, c.cutoff_at) AS n
            WHERE n.contract_seq = s.contract_seq AND n.in_force <> s.in_force""")
        self.assertTrue(changed, "새 사건이 상태를 바꾸지 않아 시험이 되지 않는다")
        sqlserver._run(database, "EXEC calc.run_closes; EXEC calc.make_snapshot 1;"
                                 " EXEC calc.make_snapshot 6; EXEC calc.make_rollforward 6;"
                                 " EXEC calc.make_reclose_diff 6;")
        self.assertEqual(stored(), before)

    def unbalanced_dataset(self):
        """가입 사건보다 먼저 일어난 실효가 있어 증감과 기말이 어긋나는 데이터셋."""
        dataset = self.dataset()
        events = read_source(dataset, "events")
        for event_id, changes in (
                ("000000000009-0001", {"event_date": "2025-02-05",
                                       "loaded_at": "2025-02-05T07:00:00+09:00"}),
                ("000000000009-0002", {"loaded_at": "2025-02-06T07:00:00+09:00"})):
            next(e for e in events if e["event_id"] == event_id).update(changes)
        write_source(dataset, "events", events)
        return dataset

    def test_unbalanced_rollforward_stops(self):
        database, _ = self.closed()
        # 저장된 마감본 한 줄이 바뀌면 기말로도, 다음 마감의 기초로도 드러난다
        for changed, checked in ((5, 5), (3, 5)):
            with self.subTest(changed=changed, checked=checked):
                sqlserver._run(database, f"""
                    DELETE FROM calc.rollforward WHERE close_no = {checked};
                    UPDATE TOP (1) calc.snapshots SET monthly_premium_krw += 1
                    WHERE close_no = {changed} AND paying = 1;""")
                with self.assertRaisesRegex(sqlserver.ServerError, "2025-06-30-initial: 증감이 맞지"):
                    sqlserver._run(database, "EXEC calc.run_closes;")
                self.assertEqual(sqlserver.query(database, "SELECT movement FROM calc.rollforward"
                                                           f" WHERE close_no = {checked}"), [])
                sqlserver._run(database, f"""
                    UPDATE s SET monthly_premium_krw = c.monthly_premium_krw
                    FROM calc.snapshots AS s JOIN clean.contracts AS c ON c.seq = s.contract_seq
                    WHERE s.close_no = {changed} AND s.paying = 1;
                    EXEC calc.run_closes;""")

        # 이력이 어긋나 두 엔진의 증감이 모두 맞지 않으면 아무것도 남기지 않는다
        dataset, out = self.unbalanced_dataset(), self.tmp / "out"
        with self.assertRaisesRegex(ValueError, "증감 공식이 맞지 않는다"):
            run_closes(dataset)
        with self.assertRaisesRegex(sqlserver.ServerError, "증감이 맞지 않는다"):
            sqlserver.close_dataset(dataset, (), out)
        self.assertFalse(out.exists())
        name = sqlserver._database_name(dataset, ())
        self.assertEqual(sqlserver.query("master", "SELECT name FROM sys.databases"
                                                   f" WHERE name = '{name}'"), [])

    def test_verify_reports_difference(self):
        databases.add(sqlserver._database_name(FIXED20, ()))
        self.assertEqual(sqlserver.verify(FIXED20, ()), [])
        out, err = io.StringIO(), io.StringIO()
        with (self.wrong_close("wrong", *((old, old.replace("3, 1", "3, 0")) for old in (
                  SNAPSHOT_REINSTATEMENT, REPLAY_REINSTATEMENT))),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              self.assertRaises(SystemExit) as end):
            sqlserver.main(["verify", str(FIXED20)])
        self.assertEqual(end.exception.code, 1)
        self.assertNotIn("같다", out.getvalue())
        self.assertEqual([line.split(":")[0] for line in err.getvalue().splitlines()],
                         ["close_summary.csv", "rollforward.csv", "snapshot_2025-06-30-initial.csv",
                          "snapshot_2025-06-30-reclose.csv"])

    def failed_verify(self, *args):
        """멈춘 verify 명령의 오류 문구. 한 줄이고 종료 코드는 1이다."""
        out, err = io.StringIO(), io.StringIO()
        with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
              self.assertRaises(SystemExit) as end):
            sqlserver.main(["verify", *map(str, args)])
        self.assertEqual(end.exception.code, 1)
        self.assertNotIn("같다", out.getvalue())
        self.assertEqual(err.getvalue().count("\n"), 1, err.getvalue())
        return err.getvalue()

    def test_verify_tells_which_engine_stopped(self):
        # 실효가 가입 사건보다 먼저 일어난 이력. 증감 검사를 뺀 SQL Server는 끝까지 간다
        dataset = self.unbalanced_dataset()
        databases.add(sqlserver._database_name(dataset, ()))
        databases.add(sqlserver._database_name(FIXED20, ()))
        with self.wrong_close("검사 없음", ("IF @bad IS NOT NULL EXEC calc.stop_close @bad;", "")):
            self.assertRegex(self.failed_verify(dataset), "^SQLite만 멈췄다: .*증감 공식이 맞지 않는다")
        with self.wrong_close("한쪽만 틀림", (SNAPSHOT_REINSTATEMENT, "('reinstatement', 3, 0)")):
            self.assertRegex(self.failed_verify(FIXED20),
                             "^SQL Server만 멈췄다: 2025-06-30-initial: 증감이 맞지 않는다")
        self.assertRegex(self.failed_verify(dataset),
                         "^두 엔진이 모두 멈췄다. SQL Server: .*증감이 맞지.* SQLite: .*증감 공식이")
        # 1차 마감이 둘이면 두 엔진이 저마다 입력 오류로 멈춘다
        dataset = self.dataset()
        rows = [(c["close_id"], "2025-06-30", c["close_type"], c["cutoff_at"])
                for c in read_closes(dataset)]
        write_closes(dataset, rows)
        self.assertRegex(self.failed_verify(dataset), "^두 엔진이 모두 멈췄다.*SQLite: .*둘 이상")

    def test_stale_copies_are_removed(self):
        """강제로 끝난 실행이 남긴 사본은 하루가 지나면 다음 실행이 지운다. 다른 것은 두어야 한다."""
        name = f"/tmp/load-{'%016x'}"
        stale, fresh, other = name % 1, name % 2, "/tmp/load-test-other"

        def shell(script):
            return sqlserver._docker("exec", "--user", "0", sqlserver.CONTAINER, "bash", "-c",
                                     script).stdout.split()

        self.addCleanup(shell, f"rm -rf {stale} {fresh} {other}")
        shell(f"mkdir -p {stale}/0 {fresh}/0 {other}; touch {stale}/0/a.csv;"
              f" touch -d '25 hours ago' {stale} {other}")
        databases.add(sqlserver.load_dataset(FIXED20))
        self.assertEqual(shell(f"ls -d {stale} {fresh} {other}"), sorted([fresh, other]))

    def test_close_command_writes_results(self):
        databases.add(sqlserver._database_name(FIXED20, [B_ERR]))
        out_dir, out = self.tmp / "results", io.StringIO()
        out_dir.mkdir()
        (out_dir / "snapshot_old.csv").touch()              # 이전 실행의 마감본은 지운다
        args = ["close", str(FIXED20), "--with", str(B_ERR), "--out", str(out_dir)]
        with contextlib.redirect_stdout(out):
            sqlserver.main(args)
        lines = out.getvalue().splitlines()
        self.assertIn(str(out_dir), lines[0])
        self.assertRegex(lines[1], r"^복사 [\d.]+초, 적재 .*초, 격리 .*초, 마감 .*초, 내보내기 .*초$")
        self.assertRegex(lines[-1], r"^2025-06-30-reclose +보류 +원천 +\d+ .* 유지 +10 ")
        written = read_results(out_dir)
        self.assertEqual(len(written), 11)
        self.assertNotIn("snapshot_old.csv", written)
        # 멈추면 한 줄로 알리고 앞서 쓴 결과를 그대로 둔다
        args[1] = str(self.tmp / "없음")
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as end:
            sqlserver.main(args)
        self.assertEqual(end.exception.code, 1)
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertIn(str(self.tmp / "없음"), err.getvalue())
        self.assertEqual(read_results(out_dir), written)

    def test_broken_export_is_not_written(self):
        database, out = self.closed()
        before = read_results(out)
        real = sqlserver.BCP
        # 서버가 보낸 행 수보다 적게 받았다. 끝에서 3바이트를 잃은 경우와 한 행을 통째로 잃은 경우
        for name, cut in (("끊긴 행", "head -c -3"), ("빠진 행", "tail -z -n +5")):
            script = real[0].replace("exec 3>&1 1>&2", f"exec 3> >({cut} >&1) 1>&2")
            self.assertNotEqual(script, real[0])
            with (self.subTest(name), mock.patch.object(sqlserver, "BCP", (script, real[1])),
                  self.assertRaisesRegex(sqlserver.ServerError, "내보내지 못했다.*6 rows copied")):
                sqlserver._export(database, out)
            self.assertEqual(read_results(out), before)

    def test_users_own_database_is_left_alone(self):
        with mock.patch.object(sqlserver, "DATABASE_PREFIX", USER_PREFIX):
            name = sqlserver._database_name(FIXED20, [B_ERR])
        self.assertNotEqual(name, sqlserver._database_name(FIXED20, [B_ERR]))

    def test_large_group_is_warned_about(self):
        batch = self.tmp / "large"
        write_source(batch, "events", [event("X", pid, "premium", "2025-06-01")
                                       for pid in ("000000000014", "000000000019")])
        for limit, warned in ((4, False), (3, True)):       # 두 계약의 가입 2행과 X 2행이 한 묶음이다
            err = io.StringIO()
            with (self.subTest(limit=limit), mock.patch.object(sqlserver, "LARGE_GROUP", limit),
                  contextlib.redirect_stderr(err)):
                self.assert_same(FIXED20, [batch])
                self.assertEqual(bool(re.fullmatch(r"경고: .* 4행이다.*\n", err.getvalue())), warned,
                                 err.getvalue())

    # ------------------------------------------------------------ 글자와 파일 모양
    def test_text_is_compared_and_kept_by_bytes(self):
        pid = "000000000014"
        odd = '한글 😀 "따옴표", 역\\/사선/\t탭\n줄\r끝\x01\x1f\x7f\u2028 '
        batch = self.tmp / "bytes"
        at = {"loaded_at": "2025-06-30T07:00:00+09:00"}
        write_source(batch, "events", [
            event("E1", f"{pid} ", "premium", "2025-06-01"),            # 끝 빈칸은 다른 계약이다
            event("E1 ", pid, "premium", "2025-06-01"),                 # E1, E1+빈칸은 다른 사건
            event("E1", pid, "premium", "2025-06-01"),
            event("E1\x01", pid, "premium", "2025-06-01"),
            event(" E1", pid, "premium", "2025-06-01"),
            event("e1", pid, "premium", "2025-06-01"),
            event("E2", pid, "   ", "2025-06-01"),                      # 빈칸뿐인 종류는 결측
            event("E3", pid, "premium", "2025-06-30 ", **at),           # 보고일보다 뒤인 글자
            event("E4", pid, "lapse", ""),                              # 빈 날짜는 가입 전
            event("E5", pid, "lapse", "2025-06-02", ""),
            event("", "없음", "premium", "2025-06-04"),                  # 격리되면 번호를 짓는다
            event("", pid, "", "2025-06-04"),
            event("  ", pid, "", "2025-06-04"),                         # 빈칸은 이름으로 남는다
            event("", pid, "lapse", "2014-01-01"),
            event("", pid, "lapse", "2014-01-01"),
            event("E6", "000000000004", "premium ", "2025-06-01"),      # 만기 후, premium이 아님
            event("E7", "000000000009", "reinstatement ", "2025-06-01"),
            event(odd, "없음", odd, odd, cause=odd, source_system=odd),
            event("한글-1", pid, "premium", "2025-06-05", source_system=odd, load_batch_id=" ")])
        state = self.assert_same(FIXED20, [batch])
        self.assertEqual(len(state["quarantine"]), 13)
        self.assertIn(odd, [row[7] for row in state["events"]])

    def test_file_order_breaks_ties(self):
        # 처리 순서의 세 열이 같으면 파일에 적힌 순서다. 번호 없는 행의 이름도 그 순서로 짓는다
        pid = "000000000014"
        for kinds in (("lapse", "premium"), ("premium", "lapse")):
            batch = self.tmp / f"ties-{kinds[0]}"
            write_source(batch, "events", [event("T", pid, k, "2025-06-01") for k in kinds]
                         + [event("", "없음", "premium", "2025-06-01")])
            state = self.assert_same(FIXED20, [batch])
            self.assertIn(kinds[0], [row[2] for row in state["events"] if row[0] == "T"])
            self.assertIn("stg_id=37", [row[1] for row in state["quarantine"]])

    def test_accepts_what_sqlite_accepts(self):
        dataset = self.dataset()
        contracts = read_source(dataset, "contracts")
        contracts[0].update(sum_insured_krw="000100000000", entry_age="0")
        contracts[1].update(monthly_premium_krw="99999999999999999999")  # 가장 큰 정수가 된다
        contracts[2].update(monthly_premium_krw="9223372036854775807")
        contracts[3].update(group_id=" ", channel="가나 ")
        contracts.append({**contracts[0], "policy_id": "", "sum_insured_krw": "0"})
        contracts.append({**contracts[0], "sum_insured_krw": "100000000"})
        contracts.append({**contracts[4], "channel": contracts[4]["channel"] + " "})
        contracts.append({**contracts[5], "policy_id": contracts[5]["policy_id"] + " "})
        contracts.append({**contracts[6], "sum_insured_krw": "000", "sex": "X"})
        contracts.append({**contracts[6], "sum_insured_krw": "이천"})
        contracts.append({c: "가😀" * 57 for c in COLUMNS["contracts"]})     # 긴 행의 raw_json
        contracts[-1].update(sum_insured_krw="0")
        contracts.append({**contracts[7], "sum_insured_krw": "0",       # 0인 행이 먼저 온다
                          "created_at": "2000-01-01T00:00:00+09:00"})
        write_source(dataset, "contracts", contracts)
        closes = (dataset / "closes.csv").read_text(encoding="utf-8")
        (dataset / "closes.csv").write_text(closes + "".join(
            f"{close_id},2025-06-30,initial,{cutoff},v1,2024-10-01\n" for close_id, cutoff in (
                ("x", "2025-07-03T09:00:00+00:00"), ("x ", "2025-07-03T18:00:00-23:59"),
                ("y", "0001-01-01T09:00:00+09:00"), ("z", "9999-12-31T23:59:59+09:00"))),
            encoding="utf-8")
        state = self.assert_same(dataset)
        self.assertEqual(sorted(r[4] for r in state["quarantine"]),
                         ["conflicting_contract_resend"] * 2 + ["zero_sum_insured"] * 4)
        self.assertEqual(len(state["resends"]), 1)

    def test_file_shapes_sqlite_accepts(self):
        expected = sqlite_state(FIXED20, [B_ERR])
        for path in FIXED20.glob("*.csv"):
            text = path.read_bytes()
            for name, changed in (("CRLF", text.replace(b"\n", b"\r\n")),
                                  ("끝 줄바꿈 없음", text.rstrip(b"\n")),
                                  ("빈 줄", text.replace(b"\n", b"\n\n"))):
                (self.tmp / name).mkdir(exist_ok=True)
                (self.tmp / name / path.name).write_bytes(changed)
        for table in COLUMNS:
            write_source(self.tmp / "모두 따옴표", table, read_source(FIXED20, table),
                         quoting=csv.QUOTE_ALL)
        shutil.copy(FIXED20 / "closes.csv", self.tmp / "모두 따옴표")
        shapes = ("CRLF", "끝 줄바꿈 없음", "빈 줄", "모두 따옴표")
        for name, states in self.compare({n: (self.tmp / n, [B_ERR]) for n in shapes}).items():
            with self.subTest(shape=name):
                self.assertEqual(states, (expected, expected))

    def test_standard_files_are_copied_byte_for_byte(self):
        for folder in (FIXED20, B_ERR, B_HIST, ROOT / "data" / "full1000-control"):
            for table, columns in {**COLUMNS, "closes": CLOSE_COLUMNS}.items():
                source, copy = folder / f"{table}.csv", self.tmp / "copy.csv"
                if source.exists():
                    sqlserver._copy_csv(source, copy, columns)
                    self.assertEqual(source.read_bytes(), copy.read_bytes(), source)

    # ------------------------------------------------------------ 멈추는 조건
    def test_bad_value_stops_only_when_no_rule_holds_the_row(self):
        held = {"000000000009": "event_while_lapsed", "000000000016": "event_after_termination"}
        for pid in (*held, "000000000014"):
            inputs = {}
            for kind, day, column in (("surender", "2025-06-20", "event_type"),
                                      ("premium", "2025-06-31", "event_date")):
                batch = self.tmp / f"{pid}-{column}"
                write_source(batch, "events", [event(f"{pid}-9001", pid, kind, day)])
                inputs[column] = (FIXED20, [batch])
            if pid not in held:
                self.assert_all_stop(inputs, {column: (pid, column) for column in inputs})
                continue
            for column, states in self.compare(inputs).items():
                with self.subTest(policy_id=pid, column=column):
                    self.assert_agree(*states)
                    self.assertEqual([r[4] for r in states[0]["quarantine"]], [held[pid]])

    def test_same_inputs_stop(self):
        old = "2015-02-16 07:00:00"
        # (이름, 테이블, 고칠 행. None이면 첫 행을 고쳐 끝에 덧붙인다, 바꿀 값, 문구. 없으면 열 이름)
        cases = (
            ("담보의 계약 없음", "coverages", 0, {"policy_id": "4"}, "가리키는"),
            ("담보의 계약 번호 끝 빈칸", "coverages", 0, {"policy_id": "000000000004 "}, "가리키는"),
            ("담보의 빈 계약 번호", "coverages", 0, {"policy_id": ""}, None),
            ("거래의 사건 없음", "transactions", 0, {"event_id": "없음-0001"}, "가리키는"),
            ("사건 종류", "events", 0, {"event_type": "cancel"}, None),
            ("사건 종류 끝 빈칸", "events", 0, {"event_type": "issue "}, None),
            ("사건 종류 대문자", "events", 0, {"event_type": "ISSUE"}, None),
            ("전각 빈칸뿐인 사건 종류", "events", 0, {"event_type": "\u3000"}, None),
            ("퍼센트", "events", 0, {"event_type": "10%"}, "'10%'"),
            ("서식 기호", "events", 0, {"event_type": "%d%%s"}, "'%d%%s'"),
            ("키의 퍼센트", "coverages", 0, {"policy_id": "5%d%"}, "5%d%|MAIN"),
            ("빈 계약 번호", "contracts", 0, {"policy_id": ""}, None),
            ("빈칸뿐인 계약 번호", "contracts", 0, {"policy_id": "  "}, None),
            ("빈 사건 번호", "events", 0, {"event_id": ""}, None),
            ("빈칸뿐인 사건 번호", "events", 0, {"event_id": " "}, None),
            ("거래의 빈 사건 번호", "transactions", 0, {"event_id": ""}, None),
            ("거래의 빈 항목", "transactions", 0, {"item": ""}, None),
            ("빈 담보 코드", "coverages", 0, {"coverage_id": ""}, None),
            ("성별", "contracts", 0, {"sex": "X"}, None),
            ("성별 끝 빈칸", "contracts", 0, {"sex": "M "}, None),
            ("빈 가입금액", "contracts", 0, {"sum_insured_krw": ""}, None),
            ("음수", "contracts", 0, {"entry_age": "-1"}, None),
            ("숫자 끝 빈칸", "contracts", 0, {"entry_age": "38 "}, None),
            ("소수", "contracts", 0, {"monthly_premium_krw": "18000.0"}, None),
            ("전각 숫자", "coverages", 0, {"sum_insured_krw": "１"}, None),
            ("숫자가 아닌 금액", "transactions", 0, {"amount_krw": "오만"}, None),
            ("담보 코드", "coverages", 0, {"coverage_id": "main"}, None),
            ("거래 항목 끝 빈칸", "transactions", 0, {"item": "arrears_premium "}, None),
            ("사망 원인", "events", 0, {"cause": "unknown"}, None),
            ("빈칸뿐인 사망 원인", "events", 0, {"cause": " "}, None),
            ("빈 메타데이터", "events", 0, {"data_version": ""}, None),
            ("재전송의 빈 메타데이터", "contracts", None, {"source_system": ""}, None),
            # 뒤에서 둘째 행은 B의 해약(2025-06-30, 7/2 적재)이라 날짜 규칙에 먼저 걸리지 않는다
            ("없는 사건일", "events", -2, {"event_date": "2025-06-31"}, None),
            # 앞 10글자가 같아 규칙에 걸리지 않는다. 4바이트 글자를 둘로 세면 격리가 된다
            ("이모지가 든 사건일", "events", -2, {"event_date": "2025-06-0😀",
                                          "loaded_at": "2025-06-0😀T07:00:00+09:00"}, None),
            ("없는 생년월일", "contracts", 0, {"birth_date": "1976-13-01"}, None),
            ("가입일 모양", "contracts", 0, {"issue_date": "20150215"}, None),
            ("가입일 끝 빈칸", "contracts", 0, {"issue_date": "2015-02-15 "}, None),
            ("내용이 다른 담보", "coverages", None, {"sum_insured_krw": "1"}, "규칙이 없다"),
            ("내용이 다른 거래", "transactions", None, {"amount_krw": "1"}, "규칙이 없다"),
            ("계약 적재 시각", "contracts", 0, {"created_at": old}, None),
            ("담보 적재 시각", "coverages", 0, {"created_at": old}, None),
            ("거래 적재 시각", "transactions", 0, {"created_at": old}, None),
            ("사건 적재 시각", "events", 0, {"loaded_at": "2015-02-16T07:00:00Z"}, None),
        )
        inputs, words = {}, {}
        for name, table, number, changes, word in cases:
            dataset = self.dataset()
            rows = read_source(dataset, table)
            if number is None:
                rows.append(dict(rows[0]))
            rows[-1 if number is None else number].update(changes)
            write_source(dataset, table, rows)
            inputs[name], words[name] = (dataset, ()), (table, word or next(iter(changes)))
        self.assert_all_stop(inputs, words)

    def test_same_files_stop(self):
        inputs, words = {}, {}
        for table, columns in {**COLUMNS, "closes": CLOSE_COLUMNS}.items():
            body = (FIXED20 / f"{table}.csv").read_text(encoding="utf-8")
            header, row = body.splitlines(True)[:2]
            shapes = [("파일 없음", None, "필요한 파일이 없다"), ("빈 파일", "", "열이"),
                      ("다른 열 이름", body.replace(",", ",x", 1), "열이"),
                      ("BOM", "\ufeff" + body, "열이"),
                      ("열이 모자란 행", body.replace(row, row.rsplit(",", 1)[0] + "\n"), "2번째 줄"),
                      ("열이 남는 행", body.replace(row, row.rstrip("\n") + ",남음\n"), "2번째 줄"),
                      ("UTF-8이 아닌 글자", body.encode() + b"\xff\n", "읽지 못한다"),
                      ("너무 긴 칸", body + "x" * (csv.field_size_limit() + 1) + "\n", "읽지 못한다")]
            if table != "transactions":
                shapes.append(("제목 줄뿐", header, "데이터 행이 없다"))
            for shape, text, word in shapes:
                dataset, name = self.dataset(), f"{table} {shape}"
                (dataset / f"{table}.csv").unlink()
                if text is not None:
                    (dataset / f"{table}.csv").write_bytes(
                        text if isinstance(text, bytes) else text.encode())
                inputs[name], words[name] = (dataset, ()), (str(dataset), f"{table}.csv", word)
        # 규칙에 걸릴 행(중복 사건 키)도 열 수가 틀리면 멈춘다
        body = (FIXED20 / "events.csv").read_text(encoding="utf-8")
        row = body.splitlines()[1]
        for name, line in (("격리될 행의 모자란 열", row.rsplit(",", 1)[0]),
                           ("격리될 행의 남는 열", row + ",남음")):
            dataset = self.dataset()
            (dataset / "events.csv").write_text(body + line + "\n", encoding="utf-8")
            inputs[name], words[name] = (dataset, ()), (str(dataset / "events.csv"), "번째 줄")

        good = "x,2025-06-30,reclose,2025-07-03T18:00:00+09:00,v1,2024-10-01"
        cases = [(c, i, v) for i, c in enumerate(CLOSE_COLUMNS) for v in ("", " ")]
        cases += [("close_type", 2, "final"), ("close_type", 2, "initial "),
                  ("as_of_date", 1, "2025-06-31"), ("as_of_date", 1, "20250630"),
                  ("observation_start", 5, "2024-13-01"), ("close_id", 0, "2024-12-31-initial")]
        cases += [("cutoff_at", 3, v) for v in (
            "2025-07-03", "2025-07-03T18:00:00", "2025-07-03 18:00:00+09:00",
            "2025-06-31T18:00:00+09:00", "2025-07-03T24:00:00+09:00", "2025-07-03T18:00:00Z",
            "2025-07-03T18:00:00+24:00", "2025-07-03T18:00:00-00:00", "50%",
            "2025-07-03T18:00:00+09:00:30", "2025-07-03T18:00:00+09:00:30.500000",
            "0001-01-01T08:59:59+09:00", "9999-12-31T15:00:00+00:00")]
        for column, index, value in cases:
            dataset, name = self.dataset(), f"{column} {value!r}"
            fields = good.split(",")
            fields[index] = value
            with open(dataset / "closes.csv", "a", encoding="utf-8") as f:
                f.write(",".join(fields) + "\n")
            inputs[name], words[name] = (dataset, ()), ("closes", column, value)

        folder = self.tmp / "폴더인 파일"
        write_source(folder, "events", [event("E", "000000000014", "", "2025-06-01")])
        (folder / "contracts.csv").mkdir()
        inputs["폴더인 파일"] = (FIXED20, [folder])
        words["폴더인 파일"] = (str(folder / "contracts.csv"), "읽지 못한다")
        if os.geteuid() != 0:           # root는 권한이 없어도 읽는다
            dataset = self.dataset()
            (dataset / "events.csv").chmod(0)
            inputs["권한 없음"] = (dataset, ())
            words["권한 없음"] = (str(dataset / "events.csv"), "읽지 못한다")
            closed = self.dataset()
            closed.chmod(0)
            self.addCleanup(closed.chmod, 0o755)
            inputs["열 수 없는 폴더"], words["열 수 없는 폴더"] = (closed, ()), (str(closed),)

        missing = self.tmp / "없음"
        inputs["없는 데이터셋"], words["없는 데이터셋"] = (missing, ()), (str(missing),)
        inputs["없는 배치"], words["없는 배치"] = (FIXED20, [missing]), (str(missing),)
        empty = self.tmp / "빈 배치"
        empty.mkdir()
        shutil.copy(FIXED20 / "closes.csv", empty)          # 통제 파일은 원천이 아니다
        inputs["빈 배치"], words["빈 배치"] = (FIXED20, [empty]), (str(empty), "원천 CSV")
        for table in COLUMNS:
            batch = self.tmp / f"only-{table}"
            write_source(batch, table, [])
            inputs[table] = (FIXED20, [batch])
            words[table] = (str(batch / f"{table}.csv"), "데이터 행이 없다")
        self.assert_all_stop(inputs, words)

    def test_header_only_transactions_are_allowed(self):
        dataset = self.dataset()
        write_source(dataset, "transactions", [])
        self.assertEqual(self.assert_same(dataset)["transactions"], [])

    def test_nothing_is_cut_silently(self):
        """SQLite는 받지만 여기서는 멈추는 입력. 말없이 자르거나 버리지 않는다."""
        dataset = self.dataset()
        rows = read_source(dataset, "contracts")
        rows[0]["channel"] = "가" * 133 + "x"          # 400바이트
        write_source(dataset, "contracts", rows)
        self.assert_same(dataset)
        rows[0]["channel"] += "x"
        write_source(dataset, "contracts", rows)
        with self.assertRaisesRegex(sqlserver.ServerInputError,
                                    f"{dataset}/contracts.csv.*400바이트"):
            sqlserver.load_dataset(dataset)
        self.assertIsNotNone(sqlite_state(dataset))
        dataset = self.dataset()
        path = dataset / "events.csv"
        path.write_text(path.read_text(encoding="utf-8").rstrip("\n") + "\0\n", encoding="utf-8")
        with self.assertRaisesRegex(sqlserver.ServerInputError, "events.csv.*NUL"):
            sqlserver.load_dataset(dataset)

    def test_long_keys_do_not_hide_the_rejected_value(self):
        # 키가 아주 길어도 거절한 값은 끝까지 보인다. %는 THROW에 두 번 적혀 자리를 더 차지한다
        key, value = "%" * 400, "%" * 390 + "끝"
        for table, changes, column in (
                ("contracts", {"policy_id": key, "sex": value}, "sex"),
                ("coverages", {"policy_id": key, "coverage_id": value}, "coverage_id"),
                ("events", {"event_id": key, "event_type": value}, "event_type"),
                ("transactions", {"event_id": key, "item": value}, "item")):
            with self.subTest(table=table):
                dataset = self.dataset()
                rows = read_source(dataset, table)
                write_source(dataset, table, [{**rows[0], **changes}, *rows[1:]])
                with self.assertRaises(sqlserver.ServerInputError) as stop:
                    sqlserver.load_dataset(dataset)
                self.assertRegex(str(stop.exception), rf"^{table} %{{50,}}.*: {column}의 값 '{value}'")
        dataset = self.dataset()
        with open(dataset / "closes.csv", "a", encoding="utf-8") as f:
            f.write(f"{key},2025-06-30,reclose,{value},v1,2024-10-01\n")
        with self.assertRaisesRegex(sqlserver.ServerInputError, f"cutoff_at의 값 '{value}'"):
            sqlserver.load_dataset(dataset)

    def test_full_database_is_not_bad_input(self):
        """공간이 모자라 멈춘 것을 읽지 못하는 입력으로 알리지 않는다."""
        dataset = self.dataset()
        write_source(dataset, "events", read_source(dataset, "events") + [
            event(f"A-{i:0200}", "A", "premium", "2025-06-01") for i in range(40_000)])
        name, scripts = sqlserver._database_name(dataset, ()), sqlserver._scripts
        for file, numbers in ((name, "1101|1105"), (f"{name}_log", "9002")):
            stop_growth = (f"ALTER DATABASE [{name}]"
                           f" MODIFY FILE (NAME = [{file}], FILEGROWTH = 0);\nGO\n")
            with (self.subTest(numbers), mock.patch.object(
                    sqlserver, "_scripts", lambda names: stop_growth + scripts(names)),
                  self.assertRaisesRegex(sqlserver.ServerError, rf"^SQL 실행 실패\(({numbers})\)")):
                sqlserver.load_dataset(dataset)

    def test_failed_load_leaves_no_database(self):
        dataset = self.dataset()
        name = sqlserver.load_dataset(dataset)
        rows = read_source(dataset, "transactions")
        rows[-1]["item"] = "unknown"
        write_source(dataset, "transactions", rows)
        with self.assertRaisesRegex(sqlserver.ServerInputError, "transactions.*item.*unknown"):
            sqlserver.load_dataset(dataset)
        self.assertEqual(sqlserver.query("master", "SELECT name FROM sys.databases"
                                                   f" WHERE name = '{name}'"), [])

    def test_folder_names_do_not_reach_sql(self):
        dataset = self.dataset().rename(self.tmp / "a'];DROP DATABASE x;--$(folder) 가")
        database = sqlserver.load_dataset(dataset)
        databases.add(database)
        self.assertRegex(database, r"\A[A-Za-z0-9_]+\Z")
        self.assertNotEqual(database, sqlserver._database_name(self.tmp / "a_DROP", []))
        self.assertEqual(sqlserver.query(database, "SELECT COUNT(*) AS n FROM clean.events"),
                         [["34"]])


if __name__ == "__main__":
    unittest.main()
