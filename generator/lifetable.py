"""국가데이터처 생명표(data/reference/life_tables) 로드와 qx 조회."""
import csv
from functools import lru_cache
from pathlib import Path

_DIR = Path(__file__).resolve().parent.parent / "data" / "reference" / "life_tables"
_MIN_YEAR, _MAX_YEAR = 2020, 2025


@lru_cache(maxsize=None)
def _table(year: int) -> dict:
    out = {}
    with open(_DIR / f"lt{year}_qx.csv", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            age = 100 if r["age"] == "100+" else int(r["age"])
            out[age] = {"M": float(r["qx_male"]), "F": float(r["qx_female"])}
    return out


def qx(year: int, sex: str, age: int) -> float:
    """year는 2020~2025로 고정(clamp), 나이 100 이상은 `100+` 행."""
    year = min(max(year, _MIN_YEAR), _MAX_YEAR)
    return _table(year)[min(age, 100)][sex]
