"""영업일·월 더하기·납입기일·실효일·표준 마감일.

표준 라이브러리 `calendar`와 이름이 같지만 패키지 안(`generator.calendar`)에
있으므로 충돌하지 않는다. 이 모듈은 표준 `calendar`를 쓰지 않는다.
"""
import csv
from datetime import date, timedelta
from pathlib import Path

_HOLIDAY_FILE = (Path(__file__).resolve().parent.parent
                 / "data" / "reference" / "kr_holidays.csv")


def _load_holidays() -> frozenset:
    with open(_HOLIDAY_FILE, encoding="utf-8", newline="") as f:
        return frozenset(date.fromisoformat(r["date"]) for r in csv.DictReader(f))


HOLIDAYS = _load_holidays()


def is_business_day(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def roll_forward(d: date) -> date:
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def add_business_days(d: date, n: int) -> date:
    """d 다음의 n번째 영업일(n >= 0)."""
    while n > 0:
        d += timedelta(days=1)
        if is_business_day(d):
            n -= 1
    return d


def _month_end(year: int, month: int) -> int:
    nxt = date(year + month // 12, month % 12 + 1, 1)
    return (nxt - timedelta(days=1)).day


def add_months(d: date, n: int, day: int | None = None) -> date:
    """n개월 뒤 같은 날. 날짜는 min(day or d.day, 목표 달 말일)."""
    idx = d.year * 12 + (d.month - 1) + n
    year, month = idx // 12, idx % 12 + 1
    return date(year, month, min(day or d.day, _month_end(year, month)))


def due_date(issue: date, k: int) -> date:
    """k회차 납입기일. 가입일 기준으로 계산하므로 월말 날짜가 밀리지 않는다."""
    return add_months(issue, k - 1, issue.day)


def lapse_date(missed_due: date) -> date:
    """미납 납입기일이 속한 달의 다음 달 말일 + 1일."""
    return add_months(missed_due.replace(day=1), 2)


def standard_closes(as_of: date) -> tuple[date, date]:
    """(1차 마감일, 재마감일) = (as_of + 5영업일, 영업일로 굴린 as_of + 40일)."""
    return add_business_days(as_of, 5), roll_forward(as_of + timedelta(days=40))
