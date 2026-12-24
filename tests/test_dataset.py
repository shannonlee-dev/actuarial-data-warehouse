import csv
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

from closing.close import balance, run_closes, write_results
from closing.load import META
from generate import ASSET_SEED, ASSET_VERSION, DATASETS
from generator.assets import build_assets
from generator.dataset import build_dataset, write_assets, write_dataset

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CONTRACT_SETS = ("dev100", "full1000-control", "full1000-shifted")
ASSET_FILES = ("assets", "balance_sheet", "capital_accounts")


def read(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def assert_same_files(test, fresh, committed):
    """두 폴더의 파일 이름과 바이트가 같아야 한다."""
    names = sorted(p.name for p in committed.iterdir())
    test.assertEqual(sorted(p.name for p in fresh.iterdir()), names)
    for name in names:
        if (fresh / name).read_bytes() != (committed / name).read_bytes():
            test.fail(f"{committed / name}: 다시 만든 파일과 다르다")


class DatasetFileTest(unittest.TestCase):
    def test_regeneration_is_byte_identical(self):
        for name, n_pre, n_new, seed, variant, version in DATASETS:
            with self.subTest(dataset=name), tempfile.TemporaryDirectory() as tmp:
                write_dataset(build_dataset(n_pre, n_new, seed, variant), Path(tmp), version)
                assert_same_files(self, Path(tmp), DATA / name)
        with self.subTest(dataset="assets"), tempfile.TemporaryDirectory() as tmp:
            write_assets(build_assets(ASSET_SEED), Path(tmp), ASSET_VERSION)
            assert_same_files(self, Path(tmp), DATA / "assets")

    def test_sizes(self):
        for name, count in (("dev100", 100), ("full1000-control", 1000),
                            ("full1000-shifted", 1000)):
            ids = [r["policy_id"] for r in read(DATA / name / "contracts.csv")]
            self.assertEqual(len(ids), count, name)
            self.assertEqual(len(set(ids)), count, name)
        per_date = defaultdict(set)
        for r in read(DATA / "assets" / "assets.csv"):
            per_date[r["as_of_date_val"]].add(r["asset_id"])
        self.assertEqual({d: len(ids) for d, ids in per_date.items()},
                         {"2025-03-31": 500, "2025-06-30": 500})

    def test_variants_share_contracts(self):
        # data_version만 데이터셋마다 다르다. 그 값을 맞추면 바이트까지 같아야 한다.
        for name in ("contracts.csv", "coverages.csv"):
            control = (DATA / "full1000-control" / name).read_bytes()
            shifted = (DATA / "full1000-shifted" / name).read_bytes()
            self.assertEqual(control.replace(b"full1000-control-v1", b"full1000-shifted-v1"),
                             shifted, name)

    def test_metadata_columns_present(self):
        paths = [DATA / d / f"{t}.csv" for d in CONTRACT_SETS
                 for t in ("contracts", "coverages", "events", "transactions")]
        paths += [DATA / "assets" / f"{t}.csv" for t in ASSET_FILES]
        for path in paths:
            rows = read(path)
            self.assertTrue(rows, path)
            for column in META:
                self.assertTrue(all(r.get(column) for r in rows), f"{path}: {column}")

    def test_delivered_domestic_bond_duration(self):
        bonds = [a for a in build_assets(13500).assets
                 if a["asset_type"] in ("ktb", "special_muni_bond", "corporate_bond")]
        duration = (sum(a["book_value_krw"] * a["duration"] for a in bonds)
                    / sum(a["book_value_krw"] for a in bonds))
        self.assertTrue(10 <= duration <= 15, duration)


class GeneratedCloseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runs = {name: run_closes(DATA / name) for name in CONTRACT_SETS}

    def test_generated_data_loads_clean(self):
        for name, run in self.runs.items():
            self.assertEqual(run.quarantine, [], name)
            self.assertEqual(len(run.summary), 6, name)
            for row in run.summary:
                self.assertEqual((row["status"], row["quarantined_rows"]), ("확정", 0),
                                 (name, row["close_id"]))

    def test_committed_results_are_current(self):
        fixed20 = DATA / "fixed20"
        runs = {**self.runs, "fixed20": run_closes(fixed20),
                "fixed20-with-errors": run_closes(fixed20, [DATA / "errors" / "B-ERR"]),
                "fixed20-with-history-errors": run_closes(fixed20,
                                                          [DATA / "errors" / "B-HIST"])}
        for name, run in runs.items():
            with self.subTest(results=name), tempfile.TemporaryDirectory() as tmp:
                write_results(run, Path(tmp))
                assert_same_files(self, Path(tmp), ROOT / "results" / name)

    def test_generated_rollforward_balances(self):
        for name, run in self.runs.items():
            self.assertEqual(len(run.rollforwards), 4, name)
            for close_id, rf in run.rollforwards.items():
                self.assertEqual(balance(rf), rf["closing"], (name, close_id))


if __name__ == "__main__":
    unittest.main()
