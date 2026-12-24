import csv
import hashlib
import io
import tempfile
import unittest
from collections import defaultdict
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import generate
from closing.close import balance, run_closes, write_results
from closing.load import META, InputError
from generate import ASSET_SEED, ASSET_VERSION, DATASETS
from generator.assets import build_assets
from generator.dataset import build_dataset, iter_dataset, write_assets, write_dataset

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

    def test_streamed_files_equal_built_files(self):
        for variant in ("control", "shifted"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                streamed, built = Path(tmp) / "streamed", Path(tmp) / "built"
                write_dataset(iter_dataset(45, 55, 990010, variant), streamed, "trial-v1")
                write_dataset(build_dataset(45, 55, 990010, variant), built, "trial-v1")
                self.assertEqual(len(read(streamed / "contracts.csv")), 100)
                assert_same_files(self, streamed, built)

    def test_iter_dataset_yields_whole_contracts_in_order(self):
        items = list(iter_dataset(45, 55, 990010, "control"))
        self.assertEqual([p.policy_id for p, _, _ in items],
                         [f"{i:012d}" for i in range(1, 101)])
        for policy, events, txns in items:
            self.assertEqual({e.policy_id for e in events}, {policy.policy_id})
            self.assertLessEqual({t.event_id for t in txns}, {e.event_id for e in events})

    def test_rows_without_their_contract_are_not_dropped(self):
        # 계약이 빠진 사건·거래를 조용히 버리면 파일만 봐서는 알 수 없다
        ds = build_dataset(9, 11, 990011, "control")
        gone = ds.policies.pop(4).policy_id
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, gone):
                write_dataset(ds, Path(tmp), "trial-v1")
            self.assertFalse((Path(tmp) / "closes.csv").exists())

    def test_transaction_without_its_event_stops(self):
        ds = build_dataset(9, 11, 990011, "control")
        gone = ds.txns[4].event_id
        ds.events = [e for e in ds.events if e.event_id != gone]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, gone):
                write_dataset(ds, Path(tmp), "trial-v1")
            self.assertFalse((Path(tmp) / "closes.csv").exists())

    def test_interrupted_write_cannot_be_closed(self):
        # 다시 만들다 멈추면 앞부분만 새 파일이다. 전의 마감 목록이 남으면 그대로 마감된다
        def broken():
            yield from list(iter_dataset(9, 11, 990011, "control"))[:5]
            raise RuntimeError("중단")
        with tempfile.TemporaryDirectory() as tmp:
            write_dataset(iter_dataset(9, 11, 990011, "control"), Path(tmp), "trial-v1")
            with self.assertRaises(RuntimeError):
                write_dataset(broken(), Path(tmp), "trial-v1")
            with self.assertRaisesRegex(InputError, "closes.csv"):
                run_closes(Path(tmp))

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


class LargeDatasetTest(unittest.TestCase):
    """10만 건 정의와 쓰는 방법. 납품 시드로는 만들지 않고 작은 정의로 시험한다."""

    def test_large_definition(self):
        self.assertEqual(generate.LARGE_DATASETS, (
            ("full100k-control", 45_000, 55_000, 13200, "control", "full100k-control-v1"),
            ("full100k-shifted", 45_000, 55_000, 13200, "shifted", "full100k-shifted-v1")))

    def test_write_large_uses_given_folders(self):
        small = (("small", 9, 11, 990011, "control", "small-v1"),)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            data, results = Path(tmp) / "data", Path(tmp) / "results"
            generate.write_large(small, data, results)
            self.assertEqual(sorted(str(p.relative_to(tmp)) for p in Path(tmp).glob("*/*")),
                             ["data/small", "results/small"])
            self.assertEqual({p.name for p in (data / "small").iterdir()},
                             {"contracts.csv", "coverages.csv", "events.csv",
                              "transactions.csv", "closes.csv"})
            self.assertEqual(len(read(data / "small" / "contracts.csv")), 20)
            expected = Path(tmp) / "expected"
            write_results(run_closes(data / "small"), expected)
            assert_same_files(self, results / "small", expected)
        self.assertFalse((DATA / "small").exists())
        self.assertFalse((ROOT / "results" / "small").exists())

    def test_progress_is_printed_before_each_step(self):
        # 10만 건은 단계마다 몇 분씩 걸린다. 일을 시작하기 전에 한 줄씩 알린다
        small = tuple((name, 9, 11, 990011, variant, f"{name}-v1")
                      for name, variant in (("one", "control"), ("two", "shifted")))
        seen = []
        out = io.StringIO()

        def spy(step):
            return lambda *a, **k: seen.append((step, len(out.getvalue().splitlines())))
        with (mock.patch.object(generate, "write_dataset", spy("generate")),
              mock.patch.object(generate.close, "main", spy("close")), redirect_stdout(out)):
            generate.write_large(small, Path("data"), Path("results"))
        self.assertEqual(seen, [("generate", 1), ("close", 2), ("generate", 3), ("close", 4)])
        for line, name in zip(out.getvalue().splitlines(), ("one", "one", "two", "two")):
            self.assertIn(name, line)

    def test_large_option_writes_under_var(self):
        calls = mock.Mock()
        with (mock.patch.object(generate, "write_large", calls.write_large),
              mock.patch.object(generate, "publish_large", calls.publish_large)):
            generate.main(["--large"])
        # 두 벌을 모두 만들고 마감한 뒤에만 저장소의 해시와 요약을 바꾼다
        self.assertEqual(calls.mock_calls, [
            mock.call.write_large(generate.LARGE_DATASETS, ROOT / "var" / "data",
                                  ROOT / "var" / "results"),
            mock.call.publish_large(generate.LARGE_DATASETS, ROOT)])

    def test_publish_large_writes_hashes_and_summaries(self):
        small = tuple((name, 9, 11, 990011, variant, f"{name}-v1")
                      for name, variant in (("small-b", "shifted"), ("small-a", "control")))
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp)
            generate.write_large(small, root / "var" / "data", root / "var" / "results")
            generate.publish_large(small, root)
            hashes = (root / "data" / "full100k.sha256").read_bytes()
            lines = hashes.decode("ascii").splitlines()
            paths = [f"var/data/{name}/{table}.csv" for name in ("small-a", "small-b") for table in
                     ("closes", "contracts", "coverages", "events", "transactions")]
            self.assertEqual(lines, [f"{hashlib.sha256((root / p).read_bytes()).hexdigest()}  {p}"
                                     for p in paths])
            self.assertTrue(hashes.endswith(b"\n"))
            for name, *_ in small:      # 계약별 스냅샷과 사건 인계 파일은 커서 뺀다
                copied = root / "results" / name
                self.assertEqual({p.name for p in copied.iterdir()},
                                 {"close_summary.csv", "rollforward.csv", "reclose_diff.csv",
                                  "quarantine.csv"})
                for path in copied.iterdir():
                    self.assertEqual(path.read_bytes(),
                                     (root / "var" / "results" / name / path.name).read_bytes())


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
