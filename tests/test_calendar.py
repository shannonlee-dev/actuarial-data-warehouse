import csv
import unittest
from datetime import date
from pathlib import Path

from generator.calendar import (
    HOLIDAYS, add_business_days, add_months, due_date, is_business_day,
    lapse_date, roll_forward, standard_closes,
)

ROOT = Path(__file__).resolve().parent.parent


class CalendarTest(unittest.TestCase):
    def test_month_end_due_dates_do_not_drift(self):
        self.assertEqual(due_date(date(2024, 1, 31), 2), date(2024, 2, 29))
        self.assertEqual(due_date(date(2024, 1, 31), 3), date(2024, 3, 31))
        self.assertEqual(due_date(date(2024, 2, 29), 13), date(2025, 2, 28))
        self.assertEqual(due_date(date(2024, 2, 29), 14), date(2025, 3, 29))

    def test_lapse_date_rule(self):
        self.assertEqual(lapse_date(date(2024, 9, 15)), date(2024, 11, 1))
        self.assertEqual(lapse_date(date(2025, 1, 5)), date(2025, 3, 1))
        self.assertEqual(lapse_date(date(2024, 12, 10)), date(2025, 2, 1))

    def test_substitute_and_temporary_holidays(self):
        for s in ["2025-01-01", "2025-01-27", "2025-01-28", "2025-01-29",
                  "2025-01-30", "2025-03-03", "2025-05-05", "2025-05-06",
                  "2025-06-03", "2025-06-06", "2025-08-15", "2025-10-03",
                  "2025-10-06", "2025-10-07", "2025-10-08", "2025-10-09",
                  "2025-12-25"]:
            self.assertFalse(is_business_day(date.fromisoformat(s)), s)
        self.assertTrue(is_business_day(date(2025, 3, 4)))
        # 2017 추석 전날이 개천절과 겹쳐 10-06이 대체공휴일
        self.assertFalse(is_business_day(date(2017, 10, 6)))
        self.assertTrue(is_business_day(date(2017, 10, 10)))
        self.assertFalse(is_business_day(date(2025, 3, 8)))  # Saturday

    def test_standard_closes(self):
        self.assertEqual(standard_closes(date(2024, 12, 31)),
                         (date(2025, 1, 8), date(2025, 2, 10)))
        self.assertEqual(standard_closes(date(2025, 3, 31)),
                         (date(2025, 4, 7), date(2025, 5, 12)))
        self.assertEqual(standard_closes(date(2025, 6, 30)),
                         (date(2025, 7, 7), date(2025, 8, 11)))

    def test_helpers(self):
        self.assertEqual(roll_forward(date(2025, 3, 3)), date(2025, 3, 4))
        self.assertEqual(roll_forward(date(2025, 3, 4)), date(2025, 3, 4))
        self.assertEqual(add_business_days(date(2025, 2, 28), 1), date(2025, 3, 4))
        self.assertEqual(add_months(date(2024, 1, 31), 1), date(2024, 2, 29))
        self.assertEqual(add_months(date(2024, 1, 31), 13), date(2025, 2, 28))
        self.assertEqual(add_months(date(2024, 11, 30), 3, 31), date(2025, 2, 28))
        self.assertIn(date(2025, 1, 27), HOLIDAYS)

    def test_holiday_file_covers_all_years(self):
        with open(ROOT / "data/reference/kr_holidays.csv",
                  encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        dates = {r["date"] for r in rows}
        for y in range(2014, 2026):
            md = [f"{y}-{x}" for x in ("01-01", "03-01", "05-05", "06-06",
                                       "08-15", "10-03", "10-09", "12-25")]
            self.assertTrue(any(m in dates for m in md), y)
        for r in rows:
            self.assertTrue(r["source"].strip(), r["date"])
        self.assertEqual(min(dates), "2014-01-01")

    def test_life_tables_shape(self):
        """연도마다 0~99세와 100+가 한 줄씩 있고 확률은 0과 1 사이다."""
        for y in range(2020, 2026):
            with open(ROOT / f"data/reference/life_tables/lt{y}_qx.csv", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            with self.subTest(year=y):
                self.assertEqual([r["age"] for r in rows], [str(a) for a in range(100)] + ["100+"])
                for r in rows:
                    for sex in ("qx_male", "qx_female"):
                        self.assertTrue(0 < float(r[sex]) <= 1, (r["age"], sex))
                self.assertEqual((float(rows[-1]["qx_male"]), float(rows[-1]["qx_female"])), (1, 1))


if __name__ == "__main__":
    unittest.main()
