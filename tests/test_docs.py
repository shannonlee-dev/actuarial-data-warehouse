"""문서가 데이터·매개변수·커밋된 결과와 어긋나지 않는지 검사한다.

데이터 사전은 파일마다 제목(`### … `파일명.csv`)을 두고, 그 아래 표의 첫 칸에 열 이름을 적는다.
"""
import ast
import csv
import io
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from urllib.parse import unquote

import close
import generate
import sqlserver
from closing.close import run_closes
from closing.load import META, RULES
from generator import params
from generator.calendar import due_date

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
USAGE = ROOT / "docs" / "usage.md"
SPEC = ROOT / "warehouse.md"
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


class GuideTest(unittest.TestCase):
    def test_completion_criteria(self):
        body = sections(SPEC.read_text(encoding="utf-8"))["완료 기준"]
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
        """문서에 적은 명령의 파일과 폴더가 저장소에 있다. var/는 만들어야 생긴다."""
        for page in (README, USAGE, SPEC, PERFORMANCE):
            text = page.read_text(encoding="utf-8")
            blocks = re.findall(r"^```bash\n(.*?)^```", text, flags=re.M | re.S)
            commands = [line for block in blocks for line in block.splitlines()
                        if not line.startswith(("git clone ", "cd "))]
            commands += re.findall(r"`((?:python3|git) [^`]+)`", text)
            self.assertTrue(commands, page.name)
            for command in commands:
                for word in command.partition("#")[0].split():
                    if ("/" in word or word.endswith(".py")) and not word.startswith("var/"):
                        with self.subTest(page=page.name, command=command, word=word):
                            self.assertTrue((ROOT / word).exists())

    def test_sqlserver_example(self):
        text = USAGE.read_text(encoding="utf-8")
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
        for page in (USAGE, ROOT / "generate.py"):
            text = page.read_text(encoding="utf-8")
            with self.subTest(page=page.name):
                self.assertIn(command, text)
                self.assertNotIn("git diff --exit-code --", text)


def read_result(folder, file):
    with open(ROOT / "results" / folder / file, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def total_bytes(folder):
    files = list((ROOT / "results" / folder).iterdir())
    return len(files), sum(f.stat().st_size for f in files)


def count_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return sum(1 for _ in csv.DictReader(f))


class CommittedNumbersTest(unittest.TestCase):
    """문서에 옮긴 수가 커밋된 결과, 원천, 코드와 같다."""

    @classmethod
    def setUpClass(cls):
        cls.readme = README.read_text(encoding="utf-8")
        cls.usage = USAGE.read_text(encoding="utf-8")
        cls.spec = SPEC.read_text(encoding="utf-8")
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
        for text in (self.readme, self.spec):
            self.assertIn(f"사망 {deaths}건으로는", text)

    def test_verdicts(self):
        for file, name in (("comparison.md", "1,000건"), ("comparison-100k.md", "10만 건")):
            text = (ROOT / "results" / file).read_text(encoding="utf-8")
            total, passed, failed, skipped, judged, outside = re.search(
                r"전체 (\d+)행: PASS (\d+) · FAIL (\d+) · 비교불가 (\d+)\n"
                r"- 구간으로 판정한 행은 (\d+)개다. 그 가운데 95% 구간을 벗어난 행은 (\d+)개",
                text).groups()
            row = [r for r in rows(self.usage) if r[0].startswith(name) and file in r[0]]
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
            files, size = total_bytes(folder)
            with self.subTest(folder=folder):
                self.assertEqual(table[label], [f"{files}개", f"{size:,}", "같다"])
        self.assertEqual([table[f"`var/data/{name}`"][2] for name in self.closes], ["같다"] * 2)

    def test_quarantine_counts(self):
        for text in (self.readme, self.performance):
            self.assertEqual(set(re.findall(r"규칙 (\d+)개", text)), {str(len(RULES))})
        tests = re.findall(r"`(test_\w+)`", self.performance)
        self.assertEqual(len(tests), 2)
        for name in tests:
            self.assertIn(f"def {name}(", (ROOT / "tests" / "test_load.py").read_text("utf-8"))
        counts = []
        for folder in ("fixed20-with-errors", "fixed20-with-history-errors"):
            last = read_result(folder, "close_summary.csv")[-1]
            held = read_result(folder, "quarantine.csv")
            self.assertEqual(int(last["quarantined_rows"]), len(held))
            counts.append(len(held))
        self.assertIn(f"{counts[0]}행과 {counts[1]}행", self.readme)
        for text in (self.usage, self.spec):
            self.assertEqual(set(re.findall(r"격리 (\d+)행", text)), {str(counts[0])})

    def test_fixed20_reclose(self):
        """마감 출력의 마지막 두 줄과 재마감으로 바뀐 보험료."""
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as out:
            close.main([str(ROOT / "data" / "fixed20"), "--out", tmp])
        for text in (self.readme, self.usage):
            self.assertIn("\n".join(["```text", *out.getvalue().splitlines()[-2:], "```"]), text)
        first, second = read_result("fixed20", "close_summary.csv")[-2:]
        less = int(first["paying_premium_krw"]) - int(second["paying_premium_krw"])
        for text in (self.readme, self.usage):
            self.assertIn(f"재마감에서 월보험료가 {less:,}원 줄었다", text)
        changes = sorted(int(r["reclose_premium"]) - int(r["initial_premium"])
                         for r in read_result("fixed20", "reclose_diff.csv"))
        shown = re.findall(r"\(([−+])([\d,]+)원\)", self.usage)
        self.assertEqual(sorted(int(n.replace(",", "")) * (1 if sign == "+" else -1)
                                for sign, n in shown), changes)

    def test_rerun_with_an_early_batch_changes_the_first_close(self):
        """사전의 예. 적재 시각이 1차 마감보다 이른 해약을 더하면 1차 마감본도 바뀐다."""
        text = sections(self.dictionary)["마감본이 보존되는 범위"]
        day = re.search(r"A 계약의 ([\d-]+) 해약", text).group(1)
        loaded_at = re.search(r"적재 시각 `([^`]+)`", text).group(1)
        with open(ROOT / "data" / "fixed20" / "events.csv", encoding="utf-8", newline="") as f:
            event = {**next(csv.DictReader(f)), "event_id": "A-9001", "policy_id": "A",
                     "event_type": "surrender", "event_date": day, "loaded_at": loaded_at}
        with tempfile.TemporaryDirectory() as tmp:
            with open(Path(tmp) / "events.csv", "w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, event)
                writer.writeheader()
                writer.writerow(event)
            runs = [run_closes(ROOT / "data" / "fixed20", batches) for batches in ((), [tmp])]
        before, after = ({r["close_id"]: r for r in run.summary}["2025-06-30-initial"]
                         for run in runs)
        self.assertLess(loaded_at, before["cutoff_at"])
        self.assertEqual(after["status"], "확정")
        self.assertIn(f"유지 계약이 {before['in_force']}건에서 {after['in_force']}건으로, 월보험료가"
                      f" {before['paying_premium_krw']:,}원에서"
                      f" {after['paying_premium_krw']:,}원으로", text)

    def test_error_batches(self):
        last = read_result("fixed20-with-errors", "close_summary.csv")[-1]
        self.assertIn(f"원천 {last['source_rows']}행이 통과 {last['passed_rows']}행과"
                      f" [격리 {last['quarantined_rows']}행]", self.usage)
        before = read_result("fixed20", "close_summary.csv")[-1]
        after = read_result("fixed20-with-history-errors", "close_summary.csv")[-1]
        held = int(after["quarantined_rows"])
        self.assertIn(f"[{held}행](../results/fixed20-with-history-errors/quarantine.csv)",
                      self.usage)
        passed = count_rows(ROOT / "data" / "errors" / "B-HIST" / "events.csv") - held
        self.assertIn(f"정상 사건 {passed}행은 통과", self.usage)
        self.assertIn(f"유지 계약이 {before['in_force']}건에서 {after['in_force']}건으로",
                      self.usage)

    def test_verify_example(self):
        files, size = total_bytes("fixed20")
        self.assertIn(f"\n견준 파일 {files}개, {size:,}바이트\n", self.usage)

    def test_shift_window(self):
        """변화 표본을 말하는 곳에 해지율을 올린 기간과 회차를 함께 적는다."""
        start, end, _ = params.SHIFT
        months = "{}~{}회차".format(*params.SHIFT_MONTHS)
        row = next(" ".join(r) for r in rows(self.readme) if r[0] == "해지율 변화 표본")
        window = f"{start.year}년 {start.month}월~{end.year}년 {end.month}월의 {months}"
        for words in (window, f"이 기간에 든 {months}", "계약과 난수가 같아"):
            self.assertIn(words, row)
        # 명세의 요구는 그대로 두고, 만든 표본의 기간은 그 아래 현재 상태에 적는다
        lines = self.spec.splitlines()
        self.assertEqual([line[:5] for line in lines if window in line], ["위 5번의"])
        self.assertIn(f" {months} 해지율이 변한 표본과 변화 없는 표본을 구분한다.",
                      next(line for line in lines if line.startswith("5. ")))
        self.assertIn(f"계약과 난수가 같고, {start}~{end}의 {months} 해지율만", self.performance)
        control = self.found(r"종료 수 — 합계\(대조 표본\) \| ([\d,]+)건")
        counts = [line for line in self.dictionary.splitlines() if f"대조 {control}건" in line]
        folders = [line for line in self.dictionary.splitlines()
                   if line.startswith("|") and "해지율을 올린 변화 표본" in line]
        self.assertEqual((len(counts), len(folders)), (2, 2))
        for line in counts + folders:
            self.assertIn(f"{start}~{end}", line)

    def test_dataset_table(self):
        """사전의 계약·사건 수. 10만 건의 사건 수는 원천이 없어 성능 기록의 표와만 맞춘다."""
        table = {r[0]: r for r in rows(self.dictionary) if len(r) == 5}
        for name in ("fixed20", "dev100", "full1000-control", "full1000-shifted"):
            folder = ROOT / "data" / name
            with self.subTest(name=name):
                self.assertEqual(table[f"`data/{name}/`"][2:4], [
                    f"{count_rows(folder / file):,}" for file in ("contracts.csv", "events.csv")])
        # 성능 기록의 표는 합계가 커밋된 원천 행 수와 같다(test_source_rows)
        performance = {r[0]: r[1:] for r in rows(self.performance)}
        for i, (name, before, during, *_) in enumerate(generate.LARGE_DATASETS):
            events = performance["사건"][i]
            with self.subTest(name=name):
                self.assertEqual(table[f"`var/data/{name}/`"][2:4],
                                 [f"{before + during:,}", events])
                self.assertIn(f"`var/results/{name}/handoff_events.csv`({events}행)",
                              self.dictionary)

    def test_sqlserver_limits_in_dictionary(self):
        body = sections(self.dictionary)["SQL Server로 마감할 때"]
        self.assertEqual(re.findall(r"(\d+)만 행", body),
                         [str(sqlserver.LARGE_GROUP // 10_000)] * 2)
        self.assertIn("varchar(400)", (ROOT / "sqlserver" / "01_schema.sql").read_text("utf-8"))
        for words in ("**400바이트가 넘는 값이 있으면 SQL Server만 멈춘다.**",
                      "**NUL 문자(`\\0`)가 있으면 SQL Server만 멈춘다.**", "같은 사건 번호로 이어지면 느리다"):
            self.assertIn(words, self.dictionary)


def anchors(page):
    """GitHub이 제목에 붙이는 앵커. 소문자로 바꾸고 문장부호를 빼고 빈칸을 -로 바꾼다."""
    text = re.sub(r"^```.*?^```", "", page.read_text(encoding="utf-8"), flags=re.M | re.S)
    return {re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
            for title in re.findall(r"^#+ +(.+)$", text, flags=re.M)}


class LinkTest(unittest.TestCase):
    def test_local_links_stay_inside(self):
        pages = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
        self.assertIn(DICTIONARY, pages)
        checked = 0
        for page in pages:
            for link in re.findall(r"\]\(([^)]+)\)", page.read_text(encoding="utf-8")):
                if link.startswith(("https://", "http://")):
                    continue
                with self.subTest(page=page.name, link=link):
                    path = unquote(link.partition("#")[0])
                    target = (page.parent / path).resolve() if path else page
                    self.assertTrue(target.is_relative_to(ROOT))
                    self.assertTrue(target.is_file())
                    anchor = unquote(link.partition("#")[2])
                    if anchor and target.suffix == ".md":
                        self.assertIn(anchor, anchors(target))
                    checked += 1
        self.assertGreater(checked, 0)


if __name__ == "__main__":
    unittest.main()
