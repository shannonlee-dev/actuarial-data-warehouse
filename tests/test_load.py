import csv
import shutil
import tempfile
import unittest
from pathlib import Path

from closing.close import run_closes
from closing.load import RULES, InputError, batch_counts, connect, load

ROOT = Path(__file__).resolve().parents[1]
FIXED20 = ROOT / "data" / "fixed20"
B_ERR = ROOT / "data" / "errors" / "B-ERR"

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
