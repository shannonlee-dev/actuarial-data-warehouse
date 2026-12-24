import csv
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from closing.close import run_closes
from closing.load import META, RULES, InputError, batch_counts, connect, load

ROOT = Path(__file__).resolve().parents[1]
FIXED20 = ROOT / "data" / "fixed20"
B_ERR = ROOT / "data" / "errors" / "B-ERR"
B_HIST = ROOT / "data" / "errors" / "B-HIST"

RULE_ORDER = [
    "missing_event_type",
    "unknown_policy_id",
    "duplicate_event_id",
    "loaded_before_event",
    "event_before_issue",
    "event_after_death",
    "premium_after_maturity",
    "zero_sum_insured",
    "conflicting_contract_resend",
    "event_after_termination",
    "reinstatement_without_lapse",
    "event_while_lapsed",
]


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)

    def count(self, table):
        return self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_fixed20_loads_clean(self):
        load(self.db, FIXED20)
        self.assertEqual(self.count("quarantine"), 0)
        self.assertEqual(self.count("contracts"), 20)
        self.assertEqual(self.count("coverages"), 21)
        self.assertEqual(self.count("closes"), 6)

    def test_leading_zero_ids_survive(self):
        load(self.db, FIXED20)
        row = self.db.execute(
            "SELECT policy_id FROM contracts WHERE policy_id = '000000000004'").fetchone()
        self.assertIsNotNone(row)
        self.assertIsInstance(row[0], str)
        self.assertEqual(row[0], "000000000004")

    def test_error_batch_quarantine_counts(self):
        load(self.db, FIXED20, [B_ERR])
        counts = dict(self.db.execute(
            "SELECT rule, COUNT(*) FROM quarantine GROUP BY rule").fetchall())
        self.assertEqual(counts, {
            "missing_event_type": 5, "unknown_policy_id": 5, "duplicate_event_id": 10,
            "loaded_before_event": 2, "event_before_issue": 2, "event_after_death": 3,
            "premium_after_maturity": 2, "zero_sum_insured": 2,
            "conflicting_contract_resend": 2,
        })
        passed = self.db.execute(
            "SELECT COUNT(*) FROM events WHERE load_batch_id = 'B-ERR'").fetchone()[0]
        self.assertEqual(passed, 2)

    def test_source_equals_pass_plus_quarantine(self):
        load(self.db, FIXED20, [B_ERR])
        rows = batch_counts(self.db)
        self.assertTrue(rows)
        for batch, source, passed, quarantined in rows:
            with self.subTest(batch=batch):
                self.assertEqual(source, passed + quarantined)
        self.assertIn(("B-ERR", 35, 2, 33), rows)

    def test_quarantine_keeps_key_and_reason(self):
        load(self.db, FIXED20, [B_ERR])
        rows = self.db.execute("SELECT row_key, reason, raw_json FROM quarantine").fetchall()
        self.assertEqual(len(rows), 33)
        for row_key, reason, raw_json in rows:
            self.assertTrue(row_key)
            self.assertTrue(reason)
            self.assertTrue(raw_json)

    def test_rules_are_a_registry(self):
        self.assertEqual([rule[0] for rule in RULES], RULE_ORDER)
        source = (ROOT / "closing" / "load.py").read_text(encoding="utf-8")
        self.assertNotIn("if rule", source)
        self.assertNotIn("if name ==", source)


class HistoryTests(unittest.TestCase):
    """불가능한 이력 규칙. 계약 하나의 통과한 사건 순서로 판단한다."""

    def load_events(self, *events):
        """고정 20건에 (event_id, 사건, 사건일, 적재일) 사건만 담은 배치를 붙여 마감한다."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        columns = ("event_id", "policy_id", "event_type", "event_date", "loaded_at", "cause")
        with open(Path(tmp.name) / "events.csv", "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(columns + META)
            for event_id, kind, on, loaded in events:
                at = f"{loaded}T12:00:00+09:00"
                writer.writerow((event_id, event_id.split("-")[0], kind, on, at, "",
                                 loaded, "PAS", "HIST", at, "HIST-v1"))
        return run_closes(FIXED20, [Path(tmp.name)])

    def rules(self, run):
        return {row[1]: row[4] for row in run.quarantine}

    def test_history_batch_quarantine(self):
        db = connect()
        self.addCleanup(db.close)
        load(db, FIXED20, [B_HIST])
        self.assertEqual(dict(db.execute("SELECT row_key, rule FROM quarantine").fetchall()), {
            "000000000004-9101": "event_after_termination",
            "000000000008-9102": "event_after_termination",
            "000000000009-9101": "event_while_lapsed",
            "000000000010-9101": "event_while_lapsed",
            "000000000010-9102": "event_while_lapsed",
            "000000000010-9104": "reinstatement_without_lapse",
            "000000000014-9101": "reinstatement_without_lapse",
            "000000000016-9101": "event_after_termination",
        })
        self.assertEqual({r[0] for r in db.execute(
            "SELECT event_id FROM events WHERE load_batch_id = 'B-HIST'")},
            {"000000000008-9101", "000000000009-9102", "000000000009-9103",
             "000000000010-9103"})
        self.assertIn(("B-HIST", 12, 4, 8), batch_counts(db))

    def test_history_batch_close(self):
        run = run_closes(FIXED20, [B_HIST])
        last = run.summary[-1]
        self.assertEqual((last["close_id"], last["status"]), ("2025-06-30-reclose", "보류"))
        self.assertEqual((last["source_rows"], last["passed_rows"], last["quarantined_rows"]),
                         (91, 83, 8))
        self.assertEqual((last["in_force"], last["paying"], last["paying_premium_krw"]),
                         (11, 10, 151_800))
        causes = {row[0]: row[-1].split(";") for row in run.reclose_diffs["2025-06-30-reclose"]}
        self.assertIn("000000000009-9102", causes["000000000009"])

    def test_paid_up_with_same_day_reinstatement_passes(self):
        # 000000000009는 2025-02-01부터 실효다. 납입완료가 번호가 앞서 먼저 검사된다
        run = self.load_events(
            ("000000000009-9101", "paid_up", "2025-06-15", "2025-06-16"),
            ("000000000009-9102", "reinstatement", "2025-06-15", "2025-06-16"))
        self.assertEqual(run.quarantine, [])

    def test_out_of_order_reinstatement_is_held(self):
        run = self.load_events(
            ("000000000014-9102", "reinstatement", "2025-05-10", "2025-05-12"),
            ("000000000014-9101", "lapse", "2025-04-01", "2025-05-20"))
        self.assertEqual(self.rules(run), {"000000000014-9102": "reinstatement_without_lapse"})
        self.assertIn("000000000014-9101", {row[0] for row in run.handoff})
        self.assertEqual(run.summary[-1]["status"], "보류")

    def test_lapse_counts_from_the_next_day(self):
        # 000000000009의 실효일은 2025-02-01이다. 같은 날은 아직 실효 상태가 아니다
        run = self.load_events(
            ("000000000009-9101", "premium", "2025-02-01", "2025-06-16"),
            ("000000000009-9102", "reinstatement", "2025-02-01", "2025-06-16"),
            ("000000000009-9103", "premium", "2025-02-02", "2025-06-16"))
        self.assertEqual(self.rules(run), {"000000000009-9102": "reinstatement_without_lapse",
                                           "000000000009-9103": "event_while_lapsed"})

    def test_same_day_rank_of_lapse_and_reinstatement(self):
        # 앞선 실효(4월 1일)가 늦게 적재되어 5월 10일의 실효와 부활이 모두 통과한다.
        # 부활의 번호가 뒤라서, 번호만으로 정렬하면 유지로 잘못 본다
        run = self.load_events(
            ("000000000014-9102", "lapse", "2025-05-10", "2025-05-12"),
            ("000000000014-9101", "lapse", "2025-04-01", "2025-05-13"),
            ("000000000014-9103", "reinstatement", "2025-05-10", "2025-05-14"),
            ("000000000014-9104", "premium", "2025-06-20", "2025-06-21"))
        self.assertEqual(self.rules(run), {"000000000014-9104": "event_while_lapsed"})


class InputTests(unittest.TestCase):
    """고정 20건의 사본을 고쳐서 적재한다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dataset = self.tmp / "fixed20"
        shutil.copytree(FIXED20, self.dataset)
        self.db = connect()
        self.addCleanup(self.db.close)

    def edit(self, folder, table, change):
        """folder의 <table>.csv 행 목록을 change(rows)로 고쳐 쓴다."""
        path = folder / f"{table}.csv"
        with open(path, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        header = list(rows[0])
        change(rows)
        with open(path, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

    def resend(self, table, **changes):
        """고정 20건 <table>의 첫 행만 담은 추가 배치. changes로 값을 바꾼다."""
        batch = self.tmp / "resend"
        batch.mkdir()
        shutil.copy(FIXED20 / f"{table}.csv", batch)

        def change(rows):
            del rows[1:]
            rows[0].update(load_batch_id="RESEND", **changes)
        self.edit(batch, table, change)
        return batch

    def copy_header(self, table, folder):
        """고정 20건 <table>.csv의 제목 줄만 folder에 쓴다."""
        with open(FIXED20 / f"{table}.csv", encoding="utf-8", newline="") as f:
            (folder / f"{table}.csv").write_text(f.readline(), encoding="utf-8", newline="")

    def assert_stops(self, *words, batches=()):
        db = connect()
        self.addCleanup(db.close)
        with self.assertRaises(InputError) as caught:
            load(db, self.dataset, batches)
        for word in words:
            self.assertIn(word, str(caught.exception))
        self.assertNotIn("\n", str(caught.exception))

    def test_missing_folder(self):
        self.assert_stops("BERR", batches=[self.tmp / "BERR"])
        self.dataset = self.tmp / "fixed2O"
        self.assert_stops("fixed2O")

    def test_dataset_needs_all_five_files(self):
        for name in ("contracts", "coverages", "events", "transactions", "closes"):
            with self.subTest(file=name):
                path = self.dataset / f"{name}.csv"
                text = path.read_bytes()
                path.unlink()
                self.assert_stops("fixed20", f"{name}.csv")
                path.write_bytes(text)

    def test_batch_needs_a_source_file(self):
        batch = self.tmp / "empty"
        batch.mkdir()
        shutil.copy(FIXED20 / "closes.csv", batch)      # 통제 파일은 원천이 아니다
        self.assert_stops("empty", batches=[batch])

    def test_header_only_files(self):
        for name in ("contracts", "coverages", "events", "closes"):
            with self.subTest(file=name):
                shutil.copytree(FIXED20, self.dataset, dirs_exist_ok=True)
                self.edit(self.dataset, name, lambda rows: rows.clear())
                self.assert_stops(f"{name}.csv", "행이 없다")
        shutil.copytree(FIXED20, self.dataset, dirs_exist_ok=True)
        for name in ("contracts", "coverages", "events", "transactions"):
            with self.subTest(batch_file=name):
                batch = self.tmp / f"only-{name}"
                batch.mkdir()
                self.copy_header(name, batch)
                self.assert_stops(str(batch / f"{name}.csv"), "데이터 행이 없다",
                                  batches=[batch])
        with self.subTest(batch_file="데이터가 있는 events와 제목뿐인 transactions"):
            batch = self.resend("events", event_id="000000000004-9001")
            self.copy_header("transactions", batch)
            self.assert_stops(str(batch / "transactions.csv"), "데이터 행이 없다",
                              batches=[batch])

    def test_header_only_transactions_are_allowed(self):
        self.edit(self.dataset, "transactions", lambda rows: rows.clear())
        run = run_closes(self.dataset)
        self.assertEqual({r["status"] for r in run.summary}, {"확정"})
        self.assertEqual(run.summary[-1]["source_rows"], 75)    # 79행에서 거래 4행을 뺀다

    def assert_held(self, policy_id, quarantined, passed, premium):
        """마지막 재마감이 보류이고, 유지 10건·137,800원에서 policy_id 계약만 빠진다."""
        run = run_closes(self.dataset)
        self.assertEqual({(r[0], r[1], r[4]) for r in run.quarantine}, quarantined)
        last = run.summary[-1]
        self.assertEqual((last["close_id"], last["status"]), ("2025-06-30-reclose", "보류"))
        self.assertEqual((last["source_rows"], last["passed_rows"], last["quarantined_rows"]),
                         (79, passed, 79 - passed))
        self.assertEqual((last["in_force"], last["paying_premium_krw"]), (9, premium))
        in_force = {r.policy_id for r in run.snapshots["2025-06-30-reclose"] if r.in_force}
        self.assertNotIn(policy_id, in_force)
        return {row[0] for row in run.handoff}

    def test_children_of_quarantined_contract_do_not_stop_the_close(self):
        # 담보가 둘인 유지 계약(월 17,900원). 계약이 격리되면 그 사건도 계약이 없어 격리된다
        pid = "000000000014"
        self.edit(self.dataset, "contracts", lambda rows: next(
            r for r in rows if r["policy_id"] == pid).update(sum_insured_krw="0"))
        handoff = self.assert_held(pid, {("contracts", pid, "zero_sum_insured"),
                                         ("events", f"{pid}-0001", "unknown_policy_id")},
                                   77, 119_900)
        self.assertNotIn(f"{pid}-0001", handoff)

    def test_children_of_quarantined_event_do_not_stop_the_close(self):
        # 밀린 보험료 거래가 딸린 부활 사건(월 13,000원). 부활이 빠지면 계약은 실효로 남는다
        pid, event_id = "000000000010", "000000000010-0003"
        self.edit(self.dataset, "events", lambda rows: next(
            r for r in rows if r["event_id"] == event_id).update(event_type=""))
        handoff = self.assert_held(pid, {("events", event_id, "missing_event_type")},
                                   78, 124_800)
        self.assertNotIn(event_id, handoff)

    def test_coverage_without_contract(self):
        self.edit(self.dataset, "coverages", lambda rows: rows[0].update(policy_id="4"))
        self.assert_stops("coverages", "1행", "4|MAIN")

    def test_transaction_without_event(self):
        self.edit(self.dataset, "transactions", lambda rows: rows[0].update(event_id="없음-0001"))
        self.assert_stops("transactions", "1행", "없음-0001|arrears_premium")

    def test_unregistered_bad_value(self):
        for table, column, value, key in (
                ("events", "event_type", "cancel", "000000000004-0001"),
                ("contracts", "sex", "X", "000000000004"),
                ("contracts", "sum_insured_krw", "", "000000000004")):
            with self.subTest(column=column, value=value):
                original = (self.dataset / f"{table}.csv").read_bytes()
                self.edit(self.dataset, table, lambda rows: rows[0].update({column: value}))
                self.assert_stops(table, key, column)
                (self.dataset / f"{table}.csv").write_bytes(original)

    def test_impossible_date(self):
        for table, column, value in (("events", "event_date", "2025-06-31"),
                                     ("contracts", "birth_date", "1976-13-01"),
                                     ("contracts", "issue_date", "20150215")):
            with self.subTest(column=column, value=value):
                original = (self.dataset / f"{table}.csv").read_bytes()
                # 뒤에서 둘째 행은 B의 해약(2025-06-30, 7/2 적재)이라 날짜 규칙에 먼저 걸리지 않는다
                self.edit(self.dataset, table, lambda rows: rows[-2].update({column: value}))
                self.assert_stops(table, column, value)
                (self.dataset / f"{table}.csv").write_bytes(original)

    def rewrite(self, table, change):
        """<table>.csv를 원본에 change(텍스트)를 적용한 것으로 바꾼다."""
        text = (FIXED20 / f"{table}.csv").read_text(encoding="utf-8")
        (self.dataset / f"{table}.csv").write_text(change(text), encoding="utf-8", newline="")

    def test_wrong_number_of_fields(self):
        for table in ("contracts", "coverages", "events", "transactions", "closes"):
            for name, change in (("남는 열", lambda line: line + ",남음"),
                                 ("모자란 열", lambda line: line.rsplit(",", 1)[0])):
                with self.subTest(table=table, case=name):
                    def change_third(text):
                        lines = text.split("\n")
                        lines[2] = change(lines[2])
                        return "\n".join(lines)
                    self.rewrite(table, change_third)
                    self.assert_stops(f"{self.dataset}/{table}.csv", "3번째 줄")
                    self.rewrite(table, str)

    def test_wrong_number_of_fields_stops_even_if_a_rule_holds_the_row(self):
        # 덧붙인 행은 중복 사건 키라 열 수만 맞으면 격리된다
        first = (FIXED20 / "events.csv").read_text(encoding="utf-8").splitlines()[1]
        self.rewrite("events", lambda text: text + first + "\n")
        load(self.db, self.dataset)
        self.assertEqual(self.db.execute("SELECT rule FROM quarantine").fetchall(),
                         [("duplicate_event_id",)])
        for line in (first + ",남음", first.rsplit(",", 1)[0]):
            with self.subTest(line=line):
                self.rewrite("events", lambda text: text + line + "\n")
                self.assert_stops("events.csv", "번째 줄")

    def test_blank_keys(self):
        for table, column in (("contracts", "policy_id"), ("coverages", "policy_id"),
                              ("coverages", "coverage_id"), ("events", "event_id"),
                              ("transactions", "event_id"), ("transactions", "item")):
            for blank in ("", "  "):
                with self.subTest(table=table, column=column, blank=blank):
                    self.edit(self.dataset, table, lambda rows: rows[-1].update({column: blank}))
                    self.assert_stops(f"{table}.csv", column)
                    self.rewrite(table, str)

    def test_blank_key_on_a_held_row_is_quarantined(self):
        self.edit(self.dataset, "events",
                  lambda rows: rows.append({**rows[0], "event_id": "", "event_type": ""}))
        self.edit(self.dataset, "contracts",
                  lambda rows: rows.append({**rows[0], "policy_id": "", "sum_insured_krw": "0"}))
        load(self.db, self.dataset)
        self.assertEqual(self.db.execute("SELECT row_key, rule FROM quarantine").fetchall(),
                         [("stg_id=21", "zero_sum_insured"), ("stg_id=35", "missing_event_type")])

    def test_bad_closes(self):
        good = "x,2025-06-30,reclose,2025-07-03T18:00:00+09:00,v1,2024-10-01"
        names = ("close_id", "as_of_date", "close_type", "cutoff_at", "data_version",
                 "observation_start")
        cases = [(n, i, blank) for i, n in enumerate(names) for blank in ("", " ")]
        cases += [("close_type", 2, "final"), ("close_type", 2, "initial "),
                  ("as_of_date", 1, "2025-06-31"), ("as_of_date", 1, "20250630"),
                  ("observation_start", 5, "2024-13-01"), ("close_id", 0, "2024-12-31-initial")]
        cases += [("cutoff_at", 3, value) for value in (
            "2025-07-03", "2025-07-03T18:00:00", "2025-07-03 18:00:00+09:00",
            "2025-06-31T18:00:00+09:00", "2025-07-03T24:00:00+09:00", "2025-07-03T18:00:00Z",
            "2025-07-03T18:00:00+24:00", "2025-07-03T18:00:00-00:00", "내일",
            "2025-07-03T18:00:00+09:00:30", "2025-07-03T18:00:00+09:00:30.500000",
            "0001-01-01T00:00:00+09:00")]
        for column, index, value in cases:
            with self.subTest(column=column, value=value):
                row = good.split(",")
                row[index] = value
                self.rewrite("closes", lambda text: text + ",".join(row) + "\n")
                self.assert_stops(f"{self.dataset}/closes.csv", column)

    def test_cutoff_with_another_offset_still_loads(self):
        expected = run_closes(FIXED20).summary
        self.rewrite("closes", lambda text: text.replace("T18:00:00+09:00", "T04:30:00-04:30"))
        self.assertEqual(run_closes(self.dataset).summary, expected)

    def test_unreadable_files(self):
        def not_utf8(path):
            path.write_bytes(path.read_bytes() + b"\xff\n")

        def huge_field(path):
            with open(path, "a", encoding="utf-8") as f:
                f.write("x" * (csv.field_size_limit() + 1) + "\n")

        def no_permission(path):
            path.chmod(0)

        for table in ("contracts", "coverages", "events", "transactions", "closes"):
            for spoil in (not_utf8, huge_field, no_permission):
                if spoil is no_permission and os.geteuid() == 0:
                    continue            # root는 권한이 없어도 읽는다
                with self.subTest(table=table, case=spoil.__name__):
                    spoil(self.dataset / f"{table}.csv")
                    self.assert_stops(f"{self.dataset}/{table}.csv")
                    (self.dataset / f"{table}.csv").unlink()
                    self.rewrite(table, str)

    def test_unreadable_folders(self):
        batch = self.resend("events", event_type="")
        (batch / "contracts.csv").mkdir()
        self.assert_stops(f"{batch}/contracts.csv", batches=[batch])
        if os.geteuid() != 0:
            self.dataset.chmod(0)
            self.addCleanup(self.dataset.chmod, 0o755)
            self.assert_stops(str(self.dataset))

    def test_failed_load_leaves_no_rows(self):
        # 한 줄씩 읽고 쓰므로, 끝쪽에서 멈출 때는 앞의 행이 이미 DB에 들어가 있다
        with self.subTest(cache="기본"):
            self.assert_failed_load_leaves_no_rows(self.db)
        # 캐시가 작으면 커밋 전에 바뀐 페이지가 디스크로 넘친다. 10만 건은 기본 캐시로도 그렇다
        db = connect()
        self.addCleanup(db.close)
        db.execute("PRAGMA cache_size = 1")
        with self.subTest(cache="1쪽"):
            self.assert_failed_load_leaves_no_rows(db)

    def assert_failed_load_leaves_no_rows(self, db):
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")]
        self.assertEqual(len(tables), 11)
        for table, change, word in (
                ("events", lambda rows: rows[-1].update(cause="unknown"), "cause"),
                ("transactions", lambda rows: rows[-1].update(item="unknown"), "item"),
                ("transactions", lambda rows: rows[-1].update(event_id="없음-0001"), "없음-0001"),
                ("contracts", lambda rows: rows[-1].update(policy_id=""), "policy_id"),
                ("closes", lambda rows: rows[-1].update(cutoff_at="내일"), "cutoff_at"),
                ("closes", lambda rows: rows.clear(), "데이터 행이 없다")):
            with self.subTest(table=table, word=word):
                original = (self.dataset / f"{table}.csv").read_bytes()
                self.edit(self.dataset, table, change)
                with self.assertRaisesRegex(InputError, word):
                    load(db, self.dataset, [B_ERR])
                self.assertEqual({t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                                  for t in tables}, dict.fromkeys(tables, 0))
                (self.dataset / f"{table}.csv").write_bytes(original)
        load(db, self.dataset, [B_ERR])        # 되돌린 DB에 그대로 다시 적재할 수 있다
        self.assertIn(("B-ERR", 35, 2, 33), batch_counts(db))

    def test_database_can_spill_to_disk(self):
        # 메모리 DB는 저널도 메모리에만 둔다. 디스크로 넘칠 수 있는 임시 DB는 그렇지 않다
        self.assertNotEqual(self.db.execute("PRAGMA journal_mode").fetchone()[0], "memory")

    def test_identical_contract_resend_passes_without_second_row(self):
        load(self.db, self.dataset, [self.resend("contracts")])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM contracts").fetchone()[0], 20)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT source_table, row_key FROM resends").fetchall(),
                         [("contracts", "000000000004")])
        rows = batch_counts(self.db)
        self.assertIn(("RESEND", 1, 1, 0), rows)
        for batch, source, passed, quarantined in rows:
            self.assertEqual(source, passed + quarantined, batch)

    def test_changed_resend_without_rule_stops(self):
        # 계약에는 거르는 규칙이 있지만 담보에는 없다
        self.assert_stops("coverages", "000000000004|MAIN", "규칙이 없다",
                          batches=[self.resend("coverages", sum_insured_krw="1")])


if __name__ == "__main__":
    unittest.main()
