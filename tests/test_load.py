import unittest
from pathlib import Path

from closing.load import RULES, batch_counts, connect, load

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


if __name__ == "__main__":
    unittest.main()
