import contextlib
import csv
import io
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import close
from closing.close import (MOVEMENTS, SAME_DAY_ORDER, closes, reclose_diff, rollforward,
                           run_closes, snapshot, write_results)
from closing.load import connect, load
from generator import simulate

ROOT = Path(__file__).resolve().parents[1]
FIXED20 = ROOT / "data" / "fixed20"
B_ERR = ROOT / "data" / "errors" / "B-ERR"

ALIAS = {"D": "000000000004", "E": "000000000005", "F": "000000000006",
         "G": "000000000007", "H": "000000000008", "I": "000000000009",
         "J": "000000000010", "K": "000000000011", "L": "000000000012",
         "M": "000000000013", "N": "000000000014", "O": "000000000015",
         "P": "000000000016", "Q": "000000000017", "R": "000000000018",
         "S": "000000000019", "T": "000000000020"}


def ids(letters):
    return sorted(ALIAS.get(x, x) for x in letters.split())


# docs/fixed20-expected.md 첫 표: close_id → (유지, 납입 중, 납입 중 월보험료, 유지 계약)
EXPECTED_SNAPSHOTS = {
    "2024-12-31-initial": (14, 14, 226_500, "A D E H I J K L M N O P R S"),
    "2024-12-31-reclose": (14, 14, 226_500, "A D E H I J K L M N O P R S"),
    "2025-03-31-initial": (10, 10, 170_400, "A B E F L M N O R S"),
    "2025-03-31-reclose": (10, 10, 170_400, "A B E F L M N O R S"),
    "2025-06-30-initial": (11, 10, 170_400, "A B C E F G J L N R S"),
    "2025-06-30-reclose": (10, 9, 137_800, "A C E F G J N Q R S"),
}

# 둘째 표. 표의 부호는 표시용이고, 유출 항목은 양의 크기로 저장한다(공식에서 뺀다).
Q1 = {"opening": (14, 226_500), "prior_correction": (0, 0), "new": (2, 35_900),
      "reinstatement": (0, 0), "surrender": (2, 31_000), "lapse": (2, 27_000),
      "death": (1, 16_000), "maturity": (1, 0), "paid_up": (0, 18_000),
      "closing": (10, 170_400)}
EXPECTED_ROLLFORWARD = {
    "2025-03-31-initial": Q1,
    "2025-03-31-reclose": Q1,
    "2025-06-30-initial": {
        "opening": (10, 170_400), "prior_correction": (-1, -19_000), "new": (2, 42_000),
        "reinstatement": (1, 13_000), "surrender": (1, 11_000), "lapse": (0, 0),
        "death": (0, 0), "maturity": (0, 0), "paid_up": (0, 25_000),
        "closing": (11, 170_400)},
    "2025-06-30-reclose": {
        "opening": (10, 170_400), "prior_correction": (-1, -19_000), "new": (3, 50_400),
        "reinstatement": (1, 13_000), "surrender": (2, 31_000), "lapse": (0, 0),
        "death": (1, 21_000), "maturity": (0, 0), "paid_up": (0, 25_000),
        "closing": (10, 137_800)},
}


def balances(rf):
    """증감 공식의 좌변(건수, 보험료)."""
    count = (rf["opening"][0] + rf["prior_correction"][0] + rf["new"][0]
             + rf["reinstatement"][0] - rf["surrender"][0] - rf["lapse"][0]
             - rf["death"][0] - rf["maturity"][0])
    premium = (rf["opening"][1] + rf["prior_correction"][1] + rf["new"][1]
               + rf["reinstatement"][1] - rf["surrender"][1] - rf["lapse"][1]
               - rf["death"][1] - rf["maturity"][1] - rf["paid_up"][1])
    return count, premium


def read_csv(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


class FixedTwentyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.closed = run_closes(FIXED20)

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        load(self.db, FIXED20)
        self.closes = {c.close_id: c for c in closes(self.db)}

    def test_fixed20_snapshots(self):
        self.assertEqual(sorted(self.closes), sorted(EXPECTED_SNAPSHOTS))
        for close_id, (in_force, paying, premium, members) in EXPECTED_SNAPSHOTS.items():
            with self.subTest(close=close_id):
                c = self.closes[close_id]
                rows = snapshot(self.db, c.as_of_date, c.cutoff_at)
                self.assertEqual(sorted(r.policy_id for r in rows if r.in_force), ids(members))
                self.assertEqual(sum(r.in_force for r in rows), in_force)
                self.assertEqual(sum(r.paying for r in rows), paying)
                self.assertEqual(sum(r.monthly_premium_krw for r in rows), premium)
                for r in rows:
                    self.assertIsInstance(r.policy_id, str)
                    self.assertIsInstance(r.in_force, bool)
                    self.assertIsInstance(r.paying, bool)
                    if not r.paying:
                        self.assertEqual(r.monthly_premium_krw, 0)
                # run_closes가 저장한 마감본도 같다
                self.assertEqual(self.closed.snapshots[close_id], rows)

    def test_fixed20_rollforward(self):
        c = self.closes
        pairs = {"2025-03-31-initial": "2024-12-31-initial",
                 "2025-03-31-reclose": "2024-12-31-reclose",
                 "2025-06-30-initial": "2025-03-31-initial",
                 "2025-06-30-reclose": "2025-03-31-reclose"}
        for close_id, prev_id in pairs.items():
            with self.subTest(close=close_id):
                rf = rollforward(self.db, c[prev_id], c[close_id])
                self.assertEqual(tuple(rf), MOVEMENTS)
                self.assertEqual(rf, EXPECTED_ROLLFORWARD[close_id])
                self.assertEqual(balances(rf), rf["closing"])
                self.assertEqual(rf["paid_up"][0], 0)
        # run_closes: 직전 같은 종류 마감이 있는 마감에만 증감이 있고, 모두 맞는다
        self.assertEqual(sorted(self.closed.rollforwards), sorted(pairs))
        for close_id, rf in self.closed.rollforwards.items():
            with self.subTest(run_close=close_id):
                self.assertEqual(rf, EXPECTED_ROLLFORWARD[close_id])
                self.assertEqual(balances(rf), rf["closing"])

    def test_legacy_three_contract_story(self):
        def premium(close_id, members):
            return sum(r.monthly_premium_krw for r in self.closed.snapshots[close_id]
                       if r.policy_id in members)
        self.assertEqual(premium("2025-06-30-initial", {"A", "B", "C"}), 60_000)
        self.assertEqual(premium("2025-06-30-reclose", {"A", "B", "C"}), 40_000)
        self.assertEqual(premium("2025-06-30-reclose", {"A", "C"}), 40_000)

    def test_reclose_diff_explains_changes(self):
        c = self.closes
        rows = reclose_diff(self.db, c["2025-06-30-initial"], c["2025-06-30-reclose"])
        self.assertEqual({r[0] for r in rows}, {"B", "000000000012", "000000000017"})
        by_id = {r[0]: r for r in rows}
        self.assertEqual(by_id["B"][1:5], (True, False, 20_000, 0))
        self.assertEqual(by_id["000000000012"][1:5], (True, False, 21_000, 0))
        self.assertEqual(by_id["000000000017"][1:5], (False, True, 0, 8_400))
        self.assertEqual(by_id["B"][5], "B-0002")
        self.assertEqual(by_id["000000000012"][5], "000000000012-0002")
        self.assertEqual(by_id["000000000017"][5], "000000000017-0001")
        for r in rows:
            self.assertTrue(r[5])
        # 앞의 두 평가일은 1차와 재마감이 같다
        for as_of in ("2024-12-31", "2025-03-31"):
            with self.subTest(as_of=as_of):
                self.assertEqual(
                    reclose_diff(self.db, c[f"{as_of}-initial"], c[f"{as_of}-reclose"]), [])

    def test_handoff_has_observation_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_results(self.closed, Path(tmp))
            rows = read_csv(Path(tmp) / "handoff_events.csv")
        last_cutoff = max(c.cutoff_at for c in self.closes.values() if c.close_type == "reclose")
        passed = self.db.execute(
            "SELECT COUNT(*) FROM events WHERE loaded_at <= ?",
            (last_cutoff.isoformat(),)).fetchone()[0]
        self.assertEqual(passed, 34)
        self.assertEqual(len(rows), passed)
        for row in rows:
            self.assertEqual(row["observation_start"], "2024-10-01")
            self.assertEqual(row["observation_end"], "2025-06-30")
            self.assertEqual(row["data_version"], "fixed20-v1")
            for column in ("issue_date", "birth_date", "sex", "entry_age", "channel",
                           "pricing_basis", "monthly_premium_krw"):
                self.assertTrue(row[column], column)
        self.assertIn("000000000004-0001", {r["event_id"] for r in rows})

    def test_observation_end_is_last_valuation_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "fixed20"
            shutil.copytree(FIXED20, out)
            lines = (out / "closes.csv").read_text(encoding="utf-8").splitlines(keepends=True)
            kept = [line for line in lines if not line.startswith("2025-06-30")]
            (out / "closes.csv").write_text("".join(kept), encoding="utf-8", newline="")
            run = run_closes(out)
        self.assertEqual({row[-2] for row in run.handoff}, {"2025-03-31"})

    def test_double_coverage_counted_once(self):
        rows = [r for r in self.closed.snapshots["2025-06-30-reclose"]
                if r.policy_id == "000000000014"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].monthly_premium_krw, 17_900)

    def test_summary_counts(self):
        summary = {r["close_id"]: r for r in self.closed.summary}
        for close_id, (in_force, paying, premium, _) in EXPECTED_SNAPSHOTS.items():
            with self.subTest(close=close_id):
                row = summary[close_id]
                self.assertEqual(row["status"], "확정")
                self.assertEqual(row["quarantined_rows"], 0)
                self.assertEqual(row["source_rows"], row["passed_rows"] + row["quarantined_rows"])
                self.assertEqual((row["in_force"], row["paying"], row["paying_premium_krw"]),
                                 (in_force, paying, premium))
        # 마지막 재마감에는 원천 79행(계약 20, 담보 21, 사건 34, 거래 4)이 모두 들어온다
        self.assertEqual(summary["2025-06-30-reclose"]["source_rows"], 79)


class CutoffTests(unittest.TestCase):
    def shifted_dataset(self, tmp, loaded_at):
        """Q(000000000017)의 적재 시각 07-02T15:00을 loaded_at으로 바꾼 고정 20건."""
        out = Path(tmp) / "fixed20"
        shutil.copytree(FIXED20, out)
        for name in ("contracts.csv", "coverages.csv", "events.csv"):
            path = out / name
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace("2025-07-02T15:00:00+09:00", loaded_at),
                            encoding="utf-8", newline="")
        return out

    def q_in_force(self, loaded_at):
        with tempfile.TemporaryDirectory() as tmp:
            db = connect()
            self.addCleanup(db.close)
            load(db, self.shifted_dataset(tmp, loaded_at))
            c = {c.close_id: c for c in closes(db)}["2025-06-30-initial"]
            self.assertEqual(c.cutoff_at.isoformat(), "2025-07-01T18:00:00+09:00")
            rows = snapshot(db, c.as_of_date, c.cutoff_at)
            return any(r.policy_id == "000000000017" and r.in_force for r in rows)

    def test_cutoff_is_inclusive(self):
        self.assertTrue(self.q_in_force("2025-07-01T18:00:00+09:00"))
        self.assertFalse(self.q_in_force("2025-07-01T18:00:01+09:00"))


class SameDayOrderTests(unittest.TestCase):
    def test_three_copies_agree(self):
        sql = (ROOT / "sql" / "status.sql").read_text(encoding="utf-8")
        ranks = {kind: int(rank) for kind, rank in re.findall(r"WHEN '(\w+)' THEN (\d+)", sql)}
        self.assertEqual(ranks, {kind: i for i, kind in enumerate(SAME_DAY_ORDER)})
        self.assertEqual(simulate.SAME_DAY_ORDER, SAME_DAY_ORDER)


class CliTests(unittest.TestCase):
    """입력이 없으면 마감하지 않는다. 기본 출력 폴더를 임시 폴더로 바꿔 실행한다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("fixed20", "fixed20-with-errors"):
            shutil.copytree(ROOT / "results" / name, self.root / "results" / name)
        patch = mock.patch.object(close, "ROOT", self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def files(self):
        return {p.relative_to(self.root): p.read_bytes()
                for p in (self.root / "results").rglob("*") if p.is_file()}

    def assert_fails(self, args, *words):
        before = self.files()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                close.main([str(a) for a in args])
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue().count("\n"), 1, err.getvalue())
        for word in words:
            self.assertIn(word, err.getvalue())
        self.assertEqual(self.files(), before)

    def test_mistyped_batch(self):
        self.assert_fails([FIXED20, "--with", ROOT / "data" / "errors" / "BERR"], "BERR")

    def test_mistyped_dataset(self):
        self.assert_fails([ROOT / "data" / "fixed2O"], "fixed2O")

    def test_dataset_without_events(self):
        dataset = self.root / "data" / "fixed20"
        shutil.copytree(FIXED20, dataset)
        (dataset / "events.csv").unlink()
        self.assert_fails([dataset], "events.csv")

    def test_bad_files_are_told_in_one_line(self):
        dataset = self.root / "data" / "fixed20"
        for name, extra in (("closes.csv", b"x,,final,,,\n"), ("events.csv", b"\xff\n")):
            with self.subTest(file=name):
                shutil.copytree(FIXED20, dataset)
                with open(dataset / name, "ab") as f:
                    f.write(extra)
                self.assert_fails([dataset], str(dataset / name))
                shutil.rmtree(dataset)

    def changed_dataset(self, name, file, old, new):
        """고정 20건의 <file>에서 old를 처음 한 번만 new로 바꾼 사본."""
        dataset = Path(shutil.copytree(FIXED20, self.root / "data" / name))
        text = (dataset / file).read_text(encoding="utf-8")
        self.assertIn(old, text)
        (dataset / file).write_text(text.replace(old, new, 1), encoding="utf-8", newline="")
        return dataset

    def test_two_observation_starts(self):
        dataset = self.changed_dataset("fixed20", "closes.csv", "2024-10-01", "2024-11-01")
        self.assert_fails([dataset], "observation_start", "2024-10-01, 2024-11-01")

    def test_two_initial_closes_for_one_date(self):
        dataset = self.changed_dataset(
            "fixed20", "closes.csv", "2025-03-31-initial,2025-03-31", "x,2025-06-30")
        self.assert_fails([dataset], "2025-06-30의 1차 마감이 둘 이상")

    def test_unbalanced_rollforward(self):
        # 가입이 실효(2025-02-01)보다 하루 뒤의 일로 적혀 있다
        dataset = self.changed_dataset(
            "fixed20", "events.csv", "000000000009-0001,000000000009,issue,2022-11-10,2022-11-11",
            "000000000009-0001,000000000009,issue,2025-02-02,2025-02-02")
        self.assert_fails([dataset], "증감 공식이 맞지 않는다")

    def test_message_with_a_line_break_stays_in_one_line(self):
        dataset = self.changed_dataset("fixed20", "closes.csv", ",initial,", ',"ini\ntial",')
        self.assert_fails([dataset], "close_type의 값 'ini tial'")

    def test_out_that_cannot_be_a_folder(self):
        out = self.root / "results" / "fixed20" / "close_summary.csv"
        for path in (out, out / "below"):
            with self.subTest(out=path):
                self.assert_fails([FIXED20, "--out", path], "쓰지 못했다", str(path))

    @unittest.skipIf(os.geteuid() == 0, "root는 권한과 상관없이 쓴다")
    def test_out_without_permission(self):
        folder = self.root / "locked"
        folder.mkdir(mode=0o555)
        self.assert_fails([FIXED20, "--out", folder / "out"], "쓰지 못했다", str(folder / "out"))
        self.assert_fails([FIXED20, "--out", folder], "쓰지 못했다", str(folder))

    @unittest.skipUnless(Path("/dev/full").exists(), "늘 가득 찬 장치 /dev/full이 없다")
    def test_full_disk(self):
        out = self.root / "full"
        out.mkdir()
        (out / "handoff_events.csv").symlink_to("/dev/full")
        self.assert_fails([FIXED20, "--out", out], "쓰지 못했다", str(out), "No space left")


class RunTests(unittest.TestCase):
    def test_rerun_is_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            write_results(run_closes(FIXED20, [B_ERR]), first)
            write_results(run_closes(FIXED20, [B_ERR]), second)
            names = sorted(p.name for p in first.iterdir())
            self.assertEqual(names, sorted(p.name for p in second.iterdir()))
            for name in ["close_summary.csv", "rollforward.csv", "reclose_diff.csv",
                         "quarantine.csv", "handoff_events.csv",
                         *(f"snapshot_{c}.csv" for c in EXPECTED_SNAPSHOTS)]:
                self.assertIn(name, names)
            for name in names:
                with self.subTest(file=name):
                    data = (first / name).read_bytes()
                    self.assertEqual(data, (second / name).read_bytes())
                    self.assertFalse(data.startswith(b"\xef\xbb\xbf"))
                    self.assertNotIn(b"\r", data)

    def test_error_run_status(self):
        normal = run_closes(FIXED20)
        errors = run_closes(FIXED20, [B_ERR])
        summary = {r["close_id"]: r for r in errors.summary}
        for close_id in EXPECTED_SNAPSHOTS:
            with self.subTest(close=close_id):
                expected = "보류" if close_id == "2025-06-30-reclose" else "확정"
                self.assertEqual(summary[close_id]["status"], expected)
                self.assertEqual(errors.snapshots[close_id], normal.snapshots[close_id])
                row = summary[close_id]
                self.assertEqual(row["source_rows"], row["passed_rows"] + row["quarantined_rows"])
        self.assertEqual(summary["2025-06-30-reclose"]["quarantined_rows"], 33)
        self.assertEqual(summary["2025-06-30-initial"]["quarantined_rows"], 0)
        self.assertEqual(len(errors.quarantine), 33)
        self.assertEqual(errors.rollforwards, normal.rollforwards)


if __name__ == "__main__":
    unittest.main()
