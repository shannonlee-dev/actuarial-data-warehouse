"""저장소에 넣은 10만 건의 해시, 마감 요약, 비교표를 검사한다.

원천은 저장소에 없으므로 늘 도는 시험은 커밋된 파일만 본다. 처음부터 다시 만들어 비교하는
시험은 20~30분 걸려 `ACTUARY_LARGE=1`일 때만 돈다.
"""
import csv
import io
import os
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import generate

ROOT = Path(__file__).resolve().parents[1]
HASHES = ROOT / "data" / "full100k.sha256"
COMPARISON = ROOT / "results" / "comparison-100k.md"
CONTROL, SHIFTED = NAMES = ("full100k-control", "full100k-shifted")
SUMMARIES = ("close_summary.csv", "quarantine.csv", "reclose_diff.csv", "rollforward.csv")
SUBTRACTED = ("surrender", "lapse", "death", "maturity")


def read(name, file):
    with open(ROOT / "results" / name / file, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


class CommittedLargeTest(unittest.TestCase):
    def test_hash_file_format(self):
        text = HASHES.read_text(encoding="ascii")
        self.assertTrue(text.endswith("\n"))
        lines = text.splitlines()
        for line in lines:
            self.assertRegex(line, r"^[0-9a-f]{64}  var/data/[^ ]+\.csv$")
        self.assertEqual([line.split("  ")[1] for line in lines],
                         [f"var/data/{name}/{table}.csv" for name in NAMES for table in
                          ("closes", "contracts", "coverages", "events", "transactions")])

    def test_both_samples_have_their_own_files(self):
        # 계약과 담보는 data_version만 다르다. 내용이 같은지는 해시로 알 수 없다
        hashes = {path: digest for digest, path in
                  (line.split("  ") for line in HASHES.read_text(encoding="ascii").splitlines())}
        for table in ("contracts", "coverages"):
            self.assertNotEqual(*(hashes[f"var/data/{name}/{table}.csv"] for name in NAMES))

    def test_only_summaries_are_committed(self):
        for name in NAMES:
            self.assertEqual(sorted(p.name for p in (ROOT / "results" / name).iterdir()),
                             list(SUMMARIES))

    def test_all_closes_are_confirmed(self):
        for name in NAMES:
            rows = read(name, "close_summary.csv")
            self.assertEqual(len(rows), 6, name)
            for r in rows:
                with self.subTest(dataset=name, close=r["close_id"]):
                    source, passed, quarantined = (int(r[c]) for c in (
                        "source_rows", "passed_rows", "quarantined_rows"))
                    self.assertEqual((r["status"], quarantined), ("확정", 0))
                    self.assertGreater(source, 0)
                    self.assertEqual(source, passed + quarantined)
            self.assertEqual(read(name, "quarantine.csv"), [], name)

    def test_rollforward_balances_and_connects(self):
        for name in NAMES:
            closes = {r["close_id"]: r for r in read(name, "close_summary.csv")}
            moves = {}
            for r in read(name, "rollforward.csv"):
                moves.setdefault(r["close_id"], {})[r["movement"]] = (int(r["count"]),
                                                                     int(r["premium_krw"]))
            days = sorted({r["as_of_date"] for r in closes.values()})
            self.assertEqual(sorted(moves), sorted(
                f"{day}-{kind}" for day in days[1:] for kind in ("initial", "reclose")))
            for close_id, m in moves.items():
                with self.subTest(dataset=name, close=close_id):
                    added = [m[k] for k in ("opening", "prior_correction", "new",
                                            "reinstatement")]
                    for i, taken in ((0, SUBTRACTED), (1, (*SUBTRACTED, "paid_up"))):
                        self.assertEqual(sum(v[i] for v in added) - sum(m[k][i] for k in taken),
                                         m["closing"][i])
                    day, kind = close_id.rsplit("-", 1)
                    before = closes[f"{days[days.index(day) - 1]}-{kind}"]
                    for edge, row in (("opening", before), ("closing", closes[close_id])):
                        self.assertEqual(m[edge], (int(row["in_force"]),
                                                   int(row["paying_premium_krw"])), edge)

    def test_comparison_is_about_100k(self):
        text = COMPARISON.read_text(encoding="utf-8")
        self.assertIn("계약 100,000건 표본의 비교표", text)
        self.assertIn("전체 100,000건", text)
        for name in NAMES:
            self.assertIn(f"`var/data/{name}`", text)
        verdicts = re.findall(r" \| (PASS|FAIL|비교불가) \|$", text, flags=re.M)
        counts = {v: verdicts.count(v) for v in ("PASS", "FAIL", "비교불가")}
        self.assertIn(f"전체 {len(verdicts)}행: " + " · ".join(
            f"{v} {n}" for v, n in counts.items()), text)

    def test_dictionary_quotes_the_comparison(self):
        dictionary = (ROOT / "docs" / "data-dictionary.md").read_text(encoding="utf-8")
        table = COMPARISON.read_text(encoding="utf-8").replace("\\~", "~")
        got = {}
        for key, pattern in (
                ("대조", r"종료 수 — 합계\(대조 표본\) \| ([\d,]+)건"),
                ("변화", r"종료 수 — 합계\(변화 표본\) \| ([\d,]+)건"),
                ("사망", r"사망 건수 — 5년, 전체 100,000건 \| ([\d,]+)건"),
                ("남", r"실제 사망은 남자 ([\d,]+)건"),
                ("여", r"실제 사망은 남자 [\d,]+건, 여자 ([\d,]+)건")):
            got[key] = re.search(pattern, table).group(1)
        self.assertEqual(dictionary.count(f"대조 {got['대조']}건, 변화 {got['변화']}건"), 2)
        self.assertIn(f"{got['사망']}건(남 {got['남']}건, 여 {got['여']}건)", dictionary)


class RegenerationTest(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("ACTUARY_LARGE") == "1",
                         "10만 건을 다시 만든다(20~30분, 디스크 약 5GB). ACTUARY_LARGE=1로 켠다")
    def test_regeneration_matches_committed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with redirect_stdout(io.StringIO()):
                generate.write_large(generate.LARGE_DATASETS, root / "var" / "data",
                                     root / "var" / "results")
                generate.publish_large(generate.LARGE_DATASETS, root)
            self.assertEqual((root / "data" / HASHES.name).read_bytes(), HASHES.read_bytes())
            for name in NAMES:
                for file in SUMMARIES:
                    with self.subTest(dataset=name, file=file):
                        self.assertEqual((root / "results" / name / file).read_bytes(),
                                         (ROOT / "results" / name / file).read_bytes())


if __name__ == "__main__":
    unittest.main()
