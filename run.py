import sqlite3
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def main():
    query = (ROOT / "sql/snapshot.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript((ROOT / "data/sample.sql").read_text(encoding="utf-8"))
        print("13 합성 계약 표본 | 평가일별 유지 계약과 월보험료")
        for cutoff in ("2025-03-31", "2025-06-30"):
            rows = db.execute(query, {"cutoff": cutoff}).fetchall()
            policies = ", ".join(policy for policy, _ in rows)
            total = sum(premium for _, premium in rows)
            print(f"{cutoff}  {len(rows)}건 ({policies})  {total:,}원")


if __name__ == "__main__":
    main()
