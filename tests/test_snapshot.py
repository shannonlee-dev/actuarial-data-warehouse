import sqlite3
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript((ROOT / "data/sample.sql").read_text())
        self.query = (ROOT / "sql/snapshot.sql").read_text()

    def snapshot(self, cutoff):
        return self.db.execute(self.query, {"cutoff": cutoff}).fetchall()

    def test_quarter_end_premiums(self):
        for cutoff, ids, total in [
            ("2025-03-31", ["A", "B"], 30000),
            ("2025-06-30", ["A", "C"], 40000),
        ]:
            with self.subTest(cutoff=cutoff):
                rows = self.snapshot(cutoff)
                self.assertEqual([key for key, _ in rows], ids)
                self.assertEqual(sum(amount for _, amount in rows), total)

    def test_issue_and_lapse_boundaries(self):
        for cutoff, expected in [
            ("2025-03-30", ["A"]),
            ("2025-03-31", ["A", "B"]),
            ("2025-04-01", ["A", "B", "C"]),
            ("2025-06-29", ["A", "B", "C"]),
            ("2025-06-30", ["A", "C"]),
        ]:
            with self.subTest(cutoff=cutoff):
                self.assertEqual([key for key, _ in self.snapshot(cutoff)], expected)

    def test_duplicate_contract_is_rejected(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("INSERT INTO contracts SELECT * FROM contracts WHERE policy_id = 'A'")
