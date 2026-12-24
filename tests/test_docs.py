"""문서가 데이터·매개변수와 어긋나지 않는지 검사한다.

데이터 사전은 파일마다 제목(`### … `파일명.csv`)을 두고, 그 아래 표의 첫 칸에 열 이름을 적는다.
"""
import ast
import csv
import re
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import unquote

from closing.load import META
from generator.calendar import due_date

ROOT = Path(__file__).resolve().parents[1]
DICTIONARY = ROOT / "docs" / "data-dictionary.md"
PARAMS = ROOT / "generator" / "params.py"
SOURCE_DIRS = ("fixed20", "errors/B-ERR", "errors/B-HIST", "dev100", "full1000-control",
               "full1000-shifted", "assets")
LABELS = ("관측", "계산", "가정")


def header(path):
    with open(path, encoding="utf-8", newline="") as f:
        return next(csv.reader(f))


def rows(text):
    """표의 행을 칸 목록으로 돌려준다."""
    return [[c.strip() for c in line.strip().strip("|").split("|")]
            for line in text.splitlines() if line.lstrip().startswith("|")]


def names(cell):
    return re.findall(r"`([^`]+)`", cell)


def sections(text):
    """제목 → 그 제목 바로 아래(다음 제목 전)의 본문."""
    parts = re.split(r"^#+ +(.+)$", text, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def described_columns(text, title_part):
    bodies = [body for title, body in sections(text).items() if title_part in title]
    return {n for body in bodies for row in rows(body) for n in names(row[0])}


def param_labels():
    """params.py의 대문자 상수 이름 → 바로 위 주석의 구분."""
    source = PARAMS.read_text(encoding="utf-8")
    lines = source.splitlines()
    labels = {}
    for node in ast.parse(source).body:
        if not isinstance(node, ast.Assign):
            continue
        comment = lines[node.lineno - 2]
        label = next(name for name in LABELS if comment.startswith(f"# {name}"))
        for target in node.targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and name.id.isupper():
                    labels[name.id] = label
    return labels


class DictionaryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DICTIONARY.read_text(encoding="utf-8")

    def test_dictionary_covers_all_columns(self):
        meta = described_columns(self.text, "메타데이터 열")
        self.assertEqual(set(META) - meta, set())
        for folder in SOURCE_DIRS:
            files = sorted((ROOT / "data" / folder).glob("*.csv"))
            self.assertTrue(files, folder)
            for path in files:
                with self.subTest(file=f"{folder}/{path.name}"):
                    columns = set(header(path))
                    if path.name != "closes.csv":
                        columns -= set(META)
                    self.assertEqual(columns - described_columns(self.text, f"`{path.name}`"),
                                     set())

    def test_dictionary_covers_result_columns(self):
        for path in sorted((ROOT / "results" / "fixed20").glob("*.csv")):
            name = "snapshot_<close_id>.csv" if path.name.startswith("snapshot_") else path.name
            with self.subTest(file=path.name):
                self.assertEqual(set(header(path)) - described_columns(self.text, f"`{name}`"),
                                 set())

    def test_dictionary_labels_every_param(self):
        documented = {}
        for row in rows(self.text):
            for name in names(row[0]):
                if name.isupper():
                    documented[name] = row
        expected = param_labels()
        self.assertGreater(len(expected), 50)
        for name, label in expected.items():
            with self.subTest(param=name):
                self.assertIn(name, documented)
                self.assertIn(label, documented[name])


class DecisionMonthRuleTest(unittest.TestCase):
    """사전에 적은 회차 규칙을 handoff_events.csv만으로 계산해 사전의 수와 맞춘다."""

    def count(self, folder):
        inside = total = observed = 0
        with open(ROOT / "results" / folder / "handoff_events.csv", encoding="utf-8",
                  newline="") as f:
            for r in csv.DictReader(f):
                if r["event_type"] not in ("lapse", "surrender"):
                    continue
                issue, on = (date.fromisoformat(r[c]) for c in ("issue_date", "event_date"))
                n = (on.year * 12 + on.month) - (issue.year * 12 + issue.month)
                if r["event_type"] == "lapse":
                    k = n - 2
                else:
                    k = n + 1 if due_date(issue, n + 1) <= on else n
                if 13 <= k <= 24:
                    total += 1
                    inside += date(2023, 7, 1) <= due_date(issue, k) <= date(2025, 6, 30)
                    observed += due_date(issue, k) >= date(2020, 7, 1)
        return inside, total, observed

    def test_counts_in_dictionary(self):
        control, shifted = self.count("full1000-control"), self.count("full1000-shifted")
        self.assertEqual((control, shifted), ((35, 107, 103), (40, 112, 108)))
        text = DICTIONARY.read_text(encoding="utf-8")
        table = [row for row in rows(text) if row[0] == "결정된 회차(위 규칙)"]
        self.assertEqual([row[2:] for row in table],
                         [[f"{a}건", f"{b}건"] for a, b in zip(control[:2], shifted[:2])])
        self.assertIn(f"대조 {control[2]}건, 변화 {shifted[2]}건", text)

    def exposure(self, folder):
        """13~24회차의 (노출, 절단 뒤 분자, 절단 뒤 노출). 절단은 다음 기일이 2025-05-01부터다."""
        cells, exits = set(), set()
        with open(ROOT / "results" / folder / "handoff_events.csv", encoding="utf-8",
                  newline="") as f:
            for r in csv.DictReader(f):
                issue, on = (date.fromisoformat(r[c]) for c in ("issue_date", "event_date"))
                n = (on.year * 12 + on.month) - (issue.year * 12 + issue.month)
                if r["event_type"] == "premium" and due_date(issue, n + 1) == on:
                    k, found = n + 1, cells
                elif r["event_type"] == "lapse":
                    k, found = n - 2, exits
                elif r["event_type"] == "surrender":
                    k, found = n + 1 if due_date(issue, n + 1) <= on else n, exits
                else:
                    continue
                if 13 <= k <= 24 and due_date(issue, k) >= date(2020, 7, 1):
                    found.add((r["policy_id"], k, due_date(issue, k + 1) < date(2025, 5, 1)))
        self.assertEqual(exits - cells, set())      # 분자는 모두 노출 안에 있다
        return len(cells), sum(cell[2] for cell in exits), sum(cell[2] for cell in cells)

    def test_exposure_in_dictionary(self):
        control, shifted = self.exposure("full1000-control"), self.exposure("full1000-shifted")
        self.assertEqual((control, shifted), ((5190, 103, 4976), (5160, 108, 4951)))
        text = DICTIONARY.read_text(encoding="utf-8")
        self.assertIn(f"대조 {control[0]:,}, 변화 {shifted[0]:,}", text)
        self.assertIn(f"대조 {control[1]}건 ÷ {control[2]:,}, 변화 {shifted[1]}건 ÷ {shifted[2]:,}",
                      text)


class ReadmeTest(unittest.TestCase):
    def test_readme_completion_criteria(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        body = sections(text)["완료 기준"]
        self.assertNotIn("- [ ]", body)
        items = re.split(r"^- \[x\] ", body, flags=re.M)[1:]
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].startswith("두 분기 말의 잔존 계약과 보험료를"))
        self.assertTrue(items[1].startswith("실행 근거와 미구현 범위를"))
        for item in items:
            with self.subTest(item=item.splitlines()[0]):
                lines = {key: line for line in item.splitlines()[1:]
                         for key in ("재현", "증빙", "한계") if f"**{key}" in line}
                self.assertEqual(set(lines), {"재현", "증빙", "한계"})
                self.assertRegex(lines["재현"], r"`python3 [^`]+`")
                self.assertRegex(lines["증빙"], r"\]\((results|docs|tests)/[^)]+\)")


class LinkTest(unittest.TestCase):
    def test_local_links_stay_inside(self):
        pages = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
        self.assertIn(DICTIONARY, pages)
        checked = 0
        for page in pages:
            for link in re.findall(r"\]\(([^)]+)\)", page.read_text(encoding="utf-8")):
                if link.startswith(("https://", "http://", "#")):
                    continue
                with self.subTest(page=page.name, link=link):
                    target = (page.parent / unquote(link.split("#")[0])).resolve()
                    self.assertTrue(target.is_relative_to(ROOT))
                    self.assertTrue(target.is_file())
                    checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
