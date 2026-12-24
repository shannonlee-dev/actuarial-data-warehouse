"""문서가 데이터·매개변수·커밋된 결과와 어긋나지 않는지 검사한다.

데이터 사전은 파일마다 제목(`### … `파일명.csv`)을 두고, 그 아래 표의 첫 칸에 열 이름을 적는다.
"""
import ast
import csv
import re
import unittest
from datetime import date
from pathlib import Path
from urllib.parse import unquote

import sqlserver
from closing.load import META, RULES
from generator.calendar import due_date

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
DICTIONARY = ROOT / "docs" / "data-dictionary.md"
PERFORMANCE = ROOT / "docs" / "performance.md"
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
        body = sections(README.read_text(encoding="utf-8"))["완료 기준"]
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


    def test_command_files_exist(self):
        """README와 성능 기록에 적은 명령의 파일과 폴더가 저장소에 있다. var/는 만들어야 생긴다."""
        for page in (README, PERFORMANCE):
            text = page.read_text(encoding="utf-8")
            blocks = re.findall(r"^```bash\n(.*?)^```", text, flags=re.M | re.S)
            commands = [line for block in blocks for line in block.splitlines()]
            commands += re.findall(r"`((?:python3|git) [^`]+)`", text)
            self.assertTrue(commands, page.name)
            for command in commands:
                for word in command.partition("#")[0].split():
                    if ("/" in word or word.endswith(".py")) and not word.startswith("var/"):
                        with self.subTest(page=page.name, command=command, word=word):
                            self.assertTrue((ROOT / word).exists())

    def test_sqlserver_example(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("python3 sqlserver.py up --accept-eula\n"
                      "python3 sqlserver.py verify data/fixed20\n"
                      "python3 sqlserver.py down\n", text)
        body = next(b for b in sections(text).values() if "up --accept-eula" in b)
        for words in ("Developer Edition", "무료", "개발·시험", "사용권에 동의"):
            self.assertIn(words, body)

    def test_reproduction_check_compares_with_the_commit(self):
        # HEAD가 없으면 git add만 해도 차이가 사라진다
        command = ("git diff --exit-code HEAD -- data/full100k.sha256 results/full100k-control"
                   " results/full100k-shifted")
        for page in (README, DICTIONARY, ROOT / "generate.py"):
            text = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                self.assertIn(command, text)
                self.assertNotIn("git diff --exit-code --", text)


def read_result(folder, file):
    with open(ROOT / "results" / folder / file, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


class CommittedNumbersTest(unittest.TestCase):
    """문서에 옮긴 10만 건의 수가 커밋된 결과와 같다."""

    @classmethod
    def setUpClass(cls):
        cls.readme = README.read_text(encoding="utf-8")
        cls.performance = PERFORMANCE.read_text(encoding="utf-8")
        cls.dictionary = DICTIONARY.read_text(encoding="utf-8")
        cls.closes = {name: {r["close_id"]: r for r in read_result(name, "close_summary.csv")}
                      for name in ("full100k-control", "full100k-shifted")}
        cls.comparison = (ROOT / "results" / "comparison-100k.md").read_text(
            encoding="utf-8").replace("\\~", "~")

    def found(self, pattern):
        return re.search(pattern, self.comparison).group(1)

    def test_last_close(self):
        last = self.closes["full100k-control"]["2025-06-30-reclose"]
        self.assertIn(f"유지 계약 {int(last['in_force']):,}건", self.readme)
        self.assertIn(f"월보험료 {int(last['paying_premium_krw']):,}원", self.readme)

    def test_reclose_changes(self):
        """재마감으로 빠진 계약 수와 보험료. 두 표본에서 같고, 원인은 모두 사망이다."""
        diffs = [read_result(name, "reclose_diff.csv") for name in self.closes]
        self.assertEqual(diffs[0], diffs[1])
        for name, closes in self.closes.items():
            deaths = {(r["close_id"]): int(r["count"]) for r in read_result(name, "rollforward.csv")
                      if r["movement"] == "death"}
            for day, label in (("2025-03-31", "3월 말"), ("2025-06-30", "6월 말")):
                rows_ = [r for r in diffs[0] if r["as_of_date"] == day]
                less = sum(int(r["initial_premium"]) - int(r["reclose_premium"]) for r in rows_)
                first, second = closes[f"{day}-initial"], closes[f"{day}-reclose"]
                with self.subTest(dataset=name, day=day):
                    self.assertEqual({(r["initial_in_force"], r["reclose_in_force"])
                                      for r in rows_}, {("1", "0")})
                    self.assertEqual(int(first["in_force"]) - int(second["in_force"]), len(rows_))
                    self.assertEqual(deaths[f"{day}-reclose"] - deaths[f"{day}-initial"],
                                     len(rows_))
                    self.assertIn(f"{label} {len(rows_)}건({less:,}원)", self.readme)

    def test_deaths_and_terminations(self):
        control = self.found(r"종료 수 — 합계\(대조 표본\) \| ([\d,]+)건")
        shifted = self.found(r"종료 수 — 합계\(변화 표본\) \| ([\d,]+)건")
        self.assertIn(f"{control}건에서 {shifted}건", self.readme)
        deaths = self.found(r"사망 건수 — 5년, 전체 100,000건 \| ([\d,]+)건")
        self.assertIn(f"사망 {deaths}건", self.readme)

    def test_verdicts(self):
        for file, name in (("comparison.md", "1,000건"), ("comparison-100k.md", "10만 건")):
            text = (ROOT / "results" / file).read_text(encoding="utf-8")
            total, passed, failed, skipped, judged, outside = re.search(
                r"전체 (\d+)행: PASS (\d+) · FAIL (\d+) · 비교불가 (\d+)\n"
                r"- 구간으로 판정한 행은 (\d+)개다. 그 가운데 95% 구간을 벗어난 행은 (\d+)개",
                text).groups()
            row = [r for r in rows(self.readme) if r[0].startswith(name) and file in r[0]]
            with self.subTest(file=file):
                self.assertEqual([r[1:] for r in row],
                                 [[total, passed, failed, skipped, f"{judged}행 중 {outside}행"]])

    def test_source_rows(self):
        """성능 기록의 테이블별 행 수를 더하면 마지막 재마감의 원천 행 수다."""
        table = {r[0]: r[1:] for r in rows(self.performance)}
        for i, name in enumerate(self.closes):
            parts = [int(table[k][i].replace(",", "")) for k in ("계약", "담보", "사건", "거래")]
            total = int(self.closes[name]["2025-06-30-reclose"]["source_rows"])
            self.assertEqual(sum(parts), total)
            self.assertEqual(table["합계"][i], f"{total:,}")

    def test_compared_files(self):
        """작은 표본은 SQLite 결과가 저장소에 있어 견준 파일 수와 크기를 다시 셀 수 있다."""
        table = {r[0]: r[1:] for r in rows(self.performance) if len(r) == 4}
        for label, folder in (("`data/fixed20`", "fixed20"),
                              ("`data/fixed20` + `B-ERR`", "fixed20-with-errors"),
                              ("`data/fixed20` + `B-HIST`", "fixed20-with-history-errors"),
                              ("`data/dev100`", "dev100"),
                              ("`data/full1000-control`", "full1000-control"),
                              ("`data/full1000-shifted`", "full1000-shifted")):
            files = list((ROOT / "results" / folder).iterdir())
            with self.subTest(folder=folder):
                self.assertEqual(table[label], [
                    f"{len(files)}개", f"{sum(f.stat().st_size for f in files):,}", "같다"])
        self.assertEqual([table[f"`var/data/{name}`"][2] for name in self.closes], ["같다"] * 2)

    def test_quarantine_counts(self):
        self.assertIn(f"규칙 {len(RULES)}개", self.readme)
        counts = []
        for folder in ("fixed20-with-errors", "fixed20-with-history-errors"):
            last = read_result(folder, "close_summary.csv")[-1]
            held = read_result(folder, "quarantine.csv")
            self.assertEqual(int(last["quarantined_rows"]), len(held))
            counts.append(len(held))
        self.assertIn(f"{counts[0]}행과 {counts[1]}행", self.readme)

    def test_sqlserver_limits_in_dictionary(self):
        self.assertIn(f"{sqlserver.LARGE_GROUP // 10_000}만 행", self.dictionary)
        self.assertIn("varchar(400)", (ROOT / "sqlserver" / "01_schema.sql").read_text("utf-8"))
        for words in ("**400바이트가 넘는 값이 있으면 SQL Server만 멈춘다.**",
                      "**NUL 문자(`\\0`)가 있으면 SQL Server만 멈춘다.**", "같은 사건 번호로 이어지면 느리다"):
            self.assertIn(words, self.dictionary)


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
