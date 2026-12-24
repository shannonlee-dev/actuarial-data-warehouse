# 13번 완성 — 정기보험 합성 데이터와 두 분기 마감 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 공개 통계에 맞춘 정기보험 합성 데이터(고정 20건·100건·1,000건 두 벌·자산 500건·오류 배치)를 만들고, 그 원장에서 두 분기 말 상태를 1차 마감·재마감으로 재구성하고 대사한다.

**Architecture:** `generator/`가 고정 시드로 원천 CSV를 만든다. `closing/`이 CSV를 SQLite staging에 적재하고, 등록된 규칙으로 통과·격리를 나누고, SQL로 평가일 스냅샷을 만들고, Python 사건 재생으로 증감을 독립 계산해 스냅샷과 대사한다. `compare.py`가 생성 결과를 공개 통계와 나란히 놓는다.

**Tech Stack:** Python 3.10+ 표준 라이브러리(`random`, `csv`, `sqlite3`, `datetime`, `dataclasses`, `unittest`), SQLite.

**Spec:** [docs/2026-12-23-synthetic-term-life-design.md](../../2026-12-23-synthetic-term-life-design.md) · 값의 근거: [research/reports/정기보험 합성 데이터 공개 통계.md](../../../research/reports/정기보험%20합성%20데이터%20공개%20통계.md)

## Global Constraints

- 작업 폴더: `/home/shannon/__dev/actuary-project/13-actuarial-data-warehouse`(독립 git 저장소). 브랜치 `synthetic-term-life`. 태스크마다 커밋하고 푸시하지 않는다. 커밋 메시지 끝에 `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Python 3.10+ 표준 라이브러리와 SQLite만 쓴다. 새 패키지를 설치하지 않는다. 이 폴더 밖의 파일을 읽지 않는다.
- `data/sample.sql`, `sql/snapshot.sql`, `run.py`, `tests/test_snapshot.py`를 바꾸지 않는다. 상위 폴더의 `make check`(`cd .. && make check`)가 계속 통과해야 한다.
- 테스트 명령: 이 폴더에서 `python3 -m unittest discover -s tests -v`.
- CSV는 UTF-8(BOM 없음), 줄바꿈 `\n`, 헤더 1줄이다.
  - 날짜는 `YYYY-MM-DD`, 시각은 `YYYY-MM-DDTHH:MM:SS+09:00`.
  - ID는 문자열이다. 앞자리 0을 보존하고 숫자로 변환하지 않는다.
  - 금액은 원 단위 정수, 비율은 소수다.
  - 결측은 빈 문자열이고, 0과 구분한다.
- 모든 원천 CSV 행에 메타데이터 열 `as_of_date, source_system, load_batch_id, created_at, data_version`을 둔다.
  - `created_at`은 그 행의 `loaded_at`과 같다.
  - `as_of_date`는 그 적재의 업무일(= `created_at`의 날짜)이다.
  - `load_batch_id`는 `{source_system}-{YYYYMMDD}`이고, 오류 배치만 `B-ERR`이다.
  - `source_system`은 계약·사건이 `PAS`, 자산이 `ALM`, 재무상태표·자본이 `GL`이다.
- 생성 매개변수는 모두 `generator/params.py`에 둔다. 값마다 주석에 `# 관측|계산|가정 — 출처` 형식으로 근거를 단다.
- 같은 시드로 다시 생성하면 바이트까지 같은 파일이 나와야 한다. 행은 키 순으로 정렬해 쓴다.
- 1,000건과 100건 데이터에는 교육용 왜곡(사망 부풀리기, 오류 행)을 넣지 않는다.

## Review Focus

1. **월말·윤일 가입** — 1/31·2/29 가입 계약의 납입기일은 그 달 말일로 맞추되, 날짜가 누적해서 밀리면 안 된다. 예: 1/31 가입 → 2/29 → 3/31. Task 1에서 고정한다.
2. **마감 시각 경계** — `loaded_at`이 마감 시각과 정확히 같은 행은 반영한다(`<=`). 평가일 당일 저녁에 적재된 행도 다음 날 마감에 반영한다. Task 4에서 고정한다.
3. **같은 DB에서 다시 실행** — 적재·마감을 두 번 돌려도 행이 중복되지 않고 결과가 같아야 한다. 매 실행은 새 메모리 DB를 쓴다. Task 4에서 고정한다.
4. **대체·임시 공휴일** — 2025-01-27, 2025-03-03, 2025-05-06, 2025-06-03(대선), 2025-10-08이 영업일 계산에서 빠져야 한다. Task 1에서 고정한다.
5. **앞자리 0이 있는 ID** — `000000000004` 같은 ID가 CSV 읽기·쓰기·SQLite를 거쳐도 문자열 그대로 남아야 한다. Task 3에서 고정한다.

---

## 파일 구조

| 경로 | 책임 |
|---|---|
| `data/reference/life_tables/lt2020_qx.csv` … `lt2025_qx.csv` | 국가데이터처 생명표(조사 폴더에서 복사, 내용 불변) |
| `data/reference/kr_holidays.csv` | `date,name,source` — 2014~2025 한국 공휴일(대체·임시 포함) |
| `generator/calendar.py` | 영업일, 월 더하기, 납입기일, 실효일, 표준 마감일 |
| `generator/params.py` | 모든 생성 매개변수와 근거 주석 |
| `generator/lifetable.py` | 생명표 로드와 qx 조회 |
| `generator/pricing.py` | 가격용 사망률, 순보험료, 부가 배수 보정, 월보험료 |
| `generator/policies.py` | `Policy` 데이터클래스와 계약 속성 표본 추출 |
| `generator/simulate.py` | 계약 한 건의 월별 사망·해지·실효·부활·만기·납입완료·수납 사건 생성 |
| `generator/assets.py` | 자산 500건, 재무상태표, K-ICS 가용자본 계정 |
| `generator/dataset.py` | 데이터셋 조립과 CSV 쓰기 |
| `generate.py` | CLI: 모든 생성 데이터셋을 `data/` 아래에 쓴다 |
| `data/fixed20/*.csv` | 손으로 쓴 고정 표본 20건과 `closes.csv` |
| `data/errors/B-ERR/*.csv` | 손으로 쓴 오류 배치 |
| `data/dev100/`, `data/full1000-control/`, `data/full1000-shifted/`, `data/assets/` | 생성 결과(커밋) |
| `sql/schema.sql` | staging·passed·quarantine 테이블 |
| `sql/status.sql` | 평가일 스냅샷 SQL(`:as_of`, `:cutoff`) |
| `closing/load.py` | 적재와 검사 규칙 목록 |
| `closing/close.py` | 스냅샷, 사건 재생 증감, 재마감 차이, 마감 실행과 결과 쓰기 |
| `close.py` | CLI: `python3 close.py <dataset_dir> [--with <batch_dir>] [--out <dir>]` |
| `compare.py` | 공개 통계 비교표 `results/comparison.md` |
| `results/<dataset>/` | 마감 결과 CSV(커밋, 증빙) |
| `docs/fixed20-expected.md` | 고정 20건의 손계산 기대값 |
| `docs/data-dictionary.md` | 데이터 사전 |

### 원천 CSV 열(모든 데이터셋 공통, 메타데이터 열은 생략)

- `contracts.csv`: `policy_id, product_id, group_id, issue_date, birth_date, entry_age, sex(M|F), term_months, pay_months, sum_insured_krw, risk_class(standard|preferred), channel(GA|captive|TM|CM|bank_other), payment_method(auto_debit|card|other), pricing_basis(KIDI8|KIDI9|KIDI10), monthly_premium_krw`
- `coverages.csv`: `policy_id, coverage_id(MAIN|ADB), sum_insured_krw, monthly_premium_krw`
- `events.csv`: `event_id, policy_id, event_type(issue|premium|surrender|lapse|reinstatement|death|maturity|paid_up), event_date, loaded_at, cause(disease|accident|빈칸)`
- `transactions.csv`: `event_id, item(premium|arrears_premium|death_benefit|adb_benefit|surrender_value), amount_krw`
- `closes.csv`: `close_id, as_of_date, close_type(initial|reclose), cutoff_at, data_version`
- 상품은 `product_id = TERM01`, `group_id = TERM01-{가입연도}`다. 계약 행의 `created_at`은 그 계약 `issue` 사건의 `loaded_at`과 같다.

---

### Task 1: 참조 자료와 달력

**Files:**
- Create: `data/reference/life_tables/lt2020_qx.csv` … `lt2025_qx.csv`(`research/research_notes/정기보험 합성 데이터 공개 통계/life_tables/`에서 그대로 복사), `data/reference/kr_holidays.csv`, `generator/__init__.py`, `generator/calendar.py`
- Test: `tests/test_calendar.py`

**Interfaces:**
- Produces:
  - `HOLIDAYS: frozenset[date]`
  - `is_business_day(d: date) -> bool`
  - `roll_forward(d: date) -> date` — d가 영업일이면 d, 아니면 다음 영업일
  - `add_business_days(d: date, n: int) -> date` — d 다음의 n번째 영업일
  - `add_months(d: date, n: int, day: int | None = None) -> date` — 목표 달의 `min(day or d.day, 말일)`
  - `due_date(issue: date, k: int) -> date` — k회차 납입기일 = `add_months(issue, k-1, issue.day)`
  - `lapse_date(missed_due: date) -> date` — missed_due가 속한 달의 다음 달 말일 + 1일
  - `standard_closes(as_of: date) -> tuple[date, date]` — (as_of + 5영업일, `roll_forward(as_of + 40일)`)

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_calendar.py`:
  - `test_month_end_due_dates_do_not_drift`
    - `due_date(date(2024,1,31),2) == date(2024,2,29)`
    - `due_date(date(2024,1,31),3) == date(2024,3,31)`
    - `due_date(date(2024,2,29),13) == date(2025,2,28)`
    - `due_date(date(2024,2,29),14) == date(2025,3,29)`
  - `test_lapse_date_rule`
    - `lapse_date(date(2024,9,15)) == date(2024,11,1)`
    - `lapse_date(date(2025,1,5)) == date(2025,3,1)`
    - `lapse_date(date(2024,12,10)) == date(2025,2,1)`
  - `test_substitute_and_temporary_holidays`: 아래 날짜 각각에 대해 `is_business_day`가 False다.
    - `2025-01-01`, `2025-01-27`, `2025-01-28`, `2025-01-29`, `2025-01-30`
    - `2025-03-03`, `2025-05-05`, `2025-05-06`
    - `2025-06-03`, `2025-06-06`, `2025-08-15`
    - `2025-10-03`, `2025-10-06`, `2025-10-07`, `2025-10-08`, `2025-10-09`
    - `2025-12-25`
    - 반면 `2025-03-04`는 True다.
  - `test_standard_closes`
    - `standard_closes(date(2024,12,31)) == (date(2025,1,8), date(2025,2,10))`
    - `standard_closes(date(2025,3,31)) == (date(2025,4,7), date(2025,5,12))`
    - `standard_closes(date(2025,6,30)) == (date(2025,7,7), date(2025,8,11))`
  - `test_holiday_file_covers_all_years`: 2014~2025 각 연도에 1/1·3/1·5/5·6/6·8/15·10/3·10/9·12/25 중 하나 이상이 목록에 있다. `source` 열이 비어 있지 않다.
  - `test_life_tables_copied_unchanged`: `lt2025_qx.csv`의 나이 40 행이 조사 폴더 원본의 같은 행과 같다. 마지막 행의 나이는 `100+`다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_calendar -v` → ImportError.
- [ ] **Step 3: 구현**
  - 생명표 CSV를 복사한다.
  - `kr_holidays.csv`를 만든다. 대상은 2014-01-01~2025-12-31이고, 「관공서의 공휴일에 관한 규정」의 공휴일, 대체공휴일, 임시공휴일, 선거일을 모두 넣는다. 각 행의 `source`에 확인한 출처를 적는다.
  - `HOLIDAYS`는 모듈을 import할 때 `Path(__file__)` 기준 상대경로로 읽는다.
- [ ] **Step 4: 실행해 통과 확인** — 같은 명령 → OK.
- [ ] **Step 5: 커밋** — `git add data/reference generator tests/test_calendar.py && git commit -m "feat: 생명표 참조 자료와 영업일·납입기일·마감일 달력"`

---

### Task 2: 매개변수와 보험료

**Files:**
- Create: `generator/params.py`, `generator/lifetable.py`, `generator/pricing.py`
- Test: `tests/test_pricing.py`

**Interfaces:**
- Consumes: 없음(생명표 CSV만 읽음).
- Produces:
  - `lifetable.qx(year: int, sex: str, age: int) -> float` — year는 2020~2025로 고정(clamp)한다. 2020년 전은 2020년표를 쓴다. 나이 100 이상은 `100+` 행을 쓴다.
  - `pricing.pricing_qx(sex: str, age: int) -> float`
  - `pricing.net_annual_premium(sex, entry_age, term_years, pay_years, sum_insured) -> float`
  - `pricing.loading(sex: str) -> float`
  - `pricing.main_premium(sex, entry_age, term_years, pay_years, sum_insured, risk_class) -> int`
  - `pricing.rider_premium(rider_sum_insured: int) -> int`
  - `params`의 상수들: 아래 값과 이름 그대로

`params.py`에 둘 값과 이름(근거는 설계 5.2절과 조사 보고서 각 절 끝의 표):

| 이름 | 값 |
|---|---|
| `SEX_MIX` | `{"M": 0.60, "F": 0.40}` |
| `ENTRY_AGE_MEAN, ENTRY_AGE_SD, ENTRY_AGE_MIN, ENTRY_AGE_MAX` | `42, 9, 19, 65` |
| `TERM_MIX` | `{"10Y": 0.20, "TO60": 0.30, "TO65": 0.20, "TO70": 0.20, "TO80": 0.10}` |
| `PAY_MIX` | `{"10Y": 0.25, "20Y": 0.35, "FULL": 0.40}` — `10Y` 상품은 항상 `FULL`(가정) |
| `MIN_TERM_YEARS` | `10` |
| `SUM_INSURED_MIX` | `{50_000_000: .15, 100_000_000: .45, 200_000_000: .20, 300_000_000: .12, 500_000_000: .08}` |
| `RISK_MIX` | `{"standard": .70, "preferred": .30}` |
| `PREFERRED_DISCOUNT` | `{"M": 0.17, "F": 0.07}` |
| `RIDER_RATE, RIDER_PREMIUM_PER_100M, RIDER_SI_CAP` | `0.30, 2_000, 100_000_000` |
| `CHANNEL_MIX` | `{"GA": .44, "captive": .26, "TM": .14, "CM": .10, "bank_other": .06}` |
| `PAYMENT_MIX` | `{"auto_debit": .95, "card": .04, "other": .01}` |
| `INTEREST` | `0.0275` |
| `PRICING_ANCHORS_QX` | `{("M",20): .000278, ("M",40): .000708, ("M",60): .003703, ("F",20): .000176, ("F",40): .000491, ("F",60): .001660}` |
| `PRICING_BASE_YEAR` | `2024` |
| `PREMIUM_ANCHORS` | 1억·60세만기·전기납·표준체 `{("M",30): 11_800, ("M",40): 15_900, ("M",50): 23_900, ("F",30): 6_700, ("F",40): 8_400, ("F",50): 11_400}` |
| `ACTUAL_MORTALITY_MULT` | `0.35` |
| `SELECT_START, SELECT_YEARS` | `0.55, 5` |
| `SUICIDE_EXCLUSION_MONTHS, SUICIDE_UPLIFT` | `24, 1.07` |
| `ACCIDENT_SHARE` | `0.10` |
| `BASE_MONTHLY_LAPSE` | `[(1,2,.003),(3,6,.020),(7,12,.012),(13,16,.022),(17,24,.014),(25,36,.011),(37,None,.008)]`, 15월은 `.026` |
| `SALES_YEAR_MULT` | `≤2021: 1.15, 2022: 1.00, ≥2023: 0.85` |
| `CHANNEL_PEAK_MULT` | 13~16월에만 `{"GA": 1.2, "captive": 1.2, "TM": 0.8, "CM": 0.7, "bank_other": 1.0}` |
| `MACRO_SHOCK` | `(date(2022,7,1), date(2023,12,31), 1.10)` |
| `PAID_UP_ANNUAL_LAPSE` | `0.008` |
| `SHIFT` | `(date(2023,7,1), date(2025,6,30), {"GA": 1.6, "other": 1.2})`, 13~24회차에만 |
| `LAPSE_SHARE` | `0.85`(나머지는 surrender) |
| `REINSTATE_RATE, REINSTATE_MAX_MONTHS` | `0.10, 12` |
| `CLAIM_LAG_CDF` | `[(0,.29),(1,.70),(2,.85),(3,.91),(6,.96),(12,.98),(36,1.0)]`(개월), `CLAIM_LAG_SPEED = 0.7` |
| `WINDOW_START, WINDOW_END, PRODUCT_LAUNCH, EXTRACT_AT` | `2020-07-01, 2025-06-30, 2014-07-01, 2025-08-31T23:59:59+09:00` |
| `BATCH_TIME, CLOSE_TIME` | `07:00`(일 배치 적재 시각), `18:00` |

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_pricing.py`:
  - `test_qx_lookup`
    - `qx(2025,"M",40)`이 `lt2025_qx.csv`의 값과 같다.
    - `qx(2017,"M",40) == qx(2020,"M",40)`
    - `qx(2025,"F",105) == 1.0`
  - `test_pricing_qx_hits_anchors`: 여섯 기준점에서 `pricing_qx(sex, age)`가 `PRICING_ANCHORS_QX`와 상대오차 1e-9 안에서 같다.
  - `test_premium_anchor_within_10pct`: 여섯 기준점에서 `main_premium(sex, age, 60-age, 60-age, 100_000_000, "standard")`가 `PREMIUM_ANCHORS` 대비 ±10% 안이다.
  - `test_preferred_and_rounding`
    - 건강체 보험료 = 표준체 × (1 − 할인율)을 10원 단위로 반올림한 값이다.
    - 모든 보험료는 10의 배수다.
  - `test_rider_premium`
    - `rider_premium(100_000_000) == 2_000`
    - `rider_premium(50_000_000) == 1_000`
  - `test_params_have_source_labels`: `params.py` 원문의 대문자 상수 대입 줄마다 같은 줄이나 바로 위 줄에 `관측`, `계산`, `가정` 중 하나가 있다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_pricing -v` → ImportError.
- [ ] **Step 3: 구현**
  - `pricing_qx`: 국민 qx(`PRICING_BASE_YEAR`) × 배수(age). 배수는 기준점 나이 20·40·60에서 `anchor/국민qx`이고, 그 사이는 선형 보간한다. 20세 미만과 60세 초과는 끝값으로 고정한다.
  - `net_annual_premium`: 연 단위 계산이다. 보험금 연말 지급, 보험료 연초 납입으로 둔다. `SI × A¹(x:n) / ä(x:m)`, 할인율은 `INTEREST`다.
  - `loading(sex)`: 그 성별 세 기준점의 `anchor / (net_annual_premium/12)` 평균이다. 이 값은 "계산"으로 표기한다.
  - `main_premium`: `round(net/12 × loading × (1 − 할인율), -1)`
- [ ] **Step 4: 실행해 통과 확인** → OK. 기준점이 ±10%를 벗어나면 매개변수를 조정해 맞추지 말고 실패 출력을 그대로 보고한다.
- [ ] **Step 5: 커밋** — `git add generator tests/test_pricing.py && git commit -m "feat: 생성 매개변수와 가격용 사망률·보험료 산출"`

---

### Task 3: 스키마, 적재, 검사 규칙, 고정 20건과 오류 배치

**Files:**
- Create: `sql/schema.sql`, `closing/__init__.py`, `closing/load.py`
- Create: `data/fixed20/{contracts,coverages,events,transactions,closes}.csv`
- Create: `data/errors/B-ERR/{contracts,events}.csv`, `docs/fixed20-expected.md`
- Test: `tests/test_load.py`

**Interfaces:**
- Produces:
  - `connect() -> sqlite3.Connection` — 새 메모리 DB에 `schema.sql`을 적용한다.
  - `load(db, dataset_dir: Path, extra_batches: Sequence[Path] = ()) -> None`
  - `RULES: list[Rule]`, `Rule = (name: str, table: str, sql_where: str, reason: str)` — 순서대로 적용하고, 한 행은 처음 걸린 규칙 하나로만 격리한다.
  - 테이블
    - `stg_*`, `contracts`, `coverages`, `events`, `transactions`(통과분), `closes`
    - `quarantine(source_table, row_key, load_batch_id, loaded_at, rule, reason, raw_json)`
  - `batch_counts(db) -> list[(load_batch_id, source_rows, passed_rows, quarantined_rows)]`

**고정 20건**(월보험료는 계약 합계다. 사건의 `loaded_at` 시각은 따로 적지 않으면 `07:00+09:00`이다)

| ID | 가입일 | 월보험료 | 사건(`event_date` → `loaded_at`) |
|---|---|---:|---|
| A | 2024-01-01 | 10,000 | — |
| B | 2025-03-31 | 20,000 | 가입 적재 2025-04-01T09:00. surrender 2025-06-30 → 2025-07-02T10:00 |
| C | 2025-04-01 | 30,000 | 가입 적재 2025-04-02 |
| 000000000004 (D) | 2015-02-15 | 18,000 | 10년만기·10년납. paid_up 2025-01-16 → 01-17. maturity 2025-02-15 → 02-17 |
| 000000000005 (E) | 2015-05-20 | 25,000 | 70세만기·10년납. paid_up 2025-04-21 → 04-22 |
| 000000000006 (F) | 2025-02-14 | 15,900 | 가입 적재 02-17 |
| 000000000007 (G) | 2025-06-30 | 12,000 | 가입 적재 2025-06-30T19:00 |
| 000000000008 (H) | 2021-08-03 | 22,000 | surrender 2025-02-20 → 02-21T10:00 |
| 000000000009 (I) | 2022-11-10 | 14,000 | lapse 2025-02-01(미납 2024-12-10) → 02-03 |
| 000000000010 (J) | 2023-03-05 | 13,000 | lapse 2025-03-01(미납 2025-01-05) → 03-04. reinstatement 2025-05-12 → 05-13, 거래 arrears_premium 65,000(01-05~05-05 5회) |
| 000000000011 (K) | 2020-09-01 | 16,000 | death 2025-02-10 disease → 02-14T10:00, death_benefit 100,000,000 |
| 000000000012 (L) | 2018-04-11 | 21,000 | death 2025-06-27 disease → 2025-07-02T11:00, death_benefit 100,000,000 |
| 000000000013 (M) | 2017-10-30 | 19,000 | death 2025-03-28 disease → 2025-04-10T10:00, death_benefit 100,000,000 |
| 000000000014 (N) | 2024-06-17 | 17,900 | 담보 MAIN 1억 15,900 + ADB 1억 2,000 |
| 000000000015 (O) | 2024-02-29 | 11,000 | surrender 2025-05-07(15회차) → 05-08T10:00 |
| 000000000016 (P) | 2022-01-20 | 9,000 | surrender 2025-03-31 → 2025-03-31T16:00 |
| 000000000017 (Q) | 2025-06-25 | 8,400 | 가입 적재 2025-07-02T15:00 |
| 000000000018 (R) | 2016-12-01 | 23,900 | — |
| 000000000019 (S) | 2020-07-01 | 6,700 | — (여성) |
| 000000000020 (T) | 2023-05-15 | 10,000 | surrender 2024-11-11 → 11-12T10:00 |

**공통 규칙**
- 모든 계약에 `issue` 사건이 있다. 표에 적재일이 없으면 가입일 다음 영업일에 적재한다.
- N을 뺀 계약은 MAIN 담보 하나이고, 담보 보험료가 계약 보험료와 같다.
- 정기 수납(`premium`) 사건은 고정 20건에 넣지 않는다.
- 그 밖의 속성(나이·성별·기간·가입금액 등)은 위 사건과 모순되지 않게 정한다. 예를 들어 D는 10년만기이므로 2025-02-15에 만기다.

**`closes.csv`**(마감 시각은 모두 `18:00:00+09:00`)

| as_of | initial | reclose |
|---|---|---|
| 2024-12-31 | 2025-01-02 | 2025-01-06 |
| 2025-03-31 | 2025-04-01 | 2025-04-03 |
| 2025-06-30 | 2025-07-01 | 2025-07-03 |

**`B-ERR`**(모든 행의 `loaded_at`은 `2025-07-02T12:00:00+09:00`이고, 고정 20건의 계약을 가리킨다). 아래 규칙 순서대로 처음 걸린 규칙 하나로 격리된다.

| 순서 | 규칙 `name`(`reason`) | 대상 | 행 수 |
|---|---|---|---:|
| 1 | `missing_event_type`(종료코드 결측) | events | 5 |
| 2 | `unknown_policy_id`(ID 앞자리 0 누락 등 계약 없음) | events | 5 — policy_id `4`, `5`, `11`, `14`, `18` |
| 3 | `duplicate_event_id`(중복 사건 키) | events | 10 — 이미 통과한 사건 ID를 같은 내용으로 다시 보냄 |
| 4 | `loaded_before_event`(보고일이 사건일보다 앞섬) | events | 2 — R·S의 death, event_date 2025-07-20 |
| 5 | `event_before_issue`(가입 전 사고) | events | 2 — C death 2025-03-15, G death 2025-06-01 |
| 6 | `event_after_death`(사망 후 사건) | events | 3 — K surrender 2025-03-05, K premium 2025-03-01, M premium 2025-04-28 |
| 7 | `premium_after_maturity`(만기 후 보험료) | events | 2 — D premium 2025-03-15, 2025-04-15 |
| 8 | `zero_sum_insured`(가입금액 0) | contracts | 2 — 새 ID `000000000021`, `000000000022` |
| 9 | `conflicting_contract_resend`(속성이 바뀐 재적재) | contracts | 2 — E의 성별을 바꿈, S의 생년월일을 바꿈 |
| — | 정상 | events | 2 — A premium 2025-06-01, J premium 2025-06-05 |

- 계약 규칙은 계약 행에 적용한다.
- 사건 규칙은 통과한 계약과, 그때까지 통과한 사망·만기 사건을 기준으로 판단한다.
- 정상 데이터에는 모든 규칙이 0건이어야 한다.
- 규칙마다 `sql_where`는 `stg_<table>` 행을 고르는 SQLite 조건식 하나다.

- [ ] **Step 1: 고정 20건, `closes.csv`, B-ERR CSV를 위 표대로 손으로 작성한다.** `docs/fixed20-expected.md`에 Task 4의 기대값 표와 손계산 과정을 옮겨 적는다.
- [ ] **Step 2: 실패하는 테스트 작성** — `tests/test_load.py`:
  - `test_fixed20_loads_clean`
    - `load(db, data/fixed20)` 후 quarantine이 0행이다.
    - 계약 20, 담보 21, closes 6행이다.
  - `test_leading_zero_ids_survive`: `contracts`에서 `000000000004`를 조회하면 문자열 `"000000000004"`다.
  - `test_error_batch_quarantine_counts`
    - fixed20 + B-ERR를 적재한다.
    - 규칙별 격리 수가 `{missing_event_type:5, unknown_policy_id:5, duplicate_event_id:10, loaded_before_event:2, event_before_issue:2, event_after_death:3, premium_after_maturity:2, zero_sum_insured:2, conflicting_contract_resend:2}`다.
    - B-ERR 배치 통과는 2행이다.
  - `test_source_equals_pass_plus_quarantine`: `batch_counts`의 모든 배치에서 `source_rows == passed_rows + quarantined_rows`다. B-ERR는 `(35, 2, 33)`이다.
  - `test_quarantine_keeps_key_and_reason`: 격리 행마다 `row_key`, `reason`, `raw_json`이 비어 있지 않다.
  - `test_rules_are_a_registry`
    - `RULES`의 이름 순서가 위 표의 1~9와 같다.
    - `closing/load.py` 안에 규칙 이름별 `if` 분기가 없다(원문 검사: `if rule`/`if name ==` 문자열 없음).
- [ ] **Step 3: 실행해 실패 확인** — `python3 -m unittest tests.test_load -v` → ImportError.
- [ ] **Step 4: 구현** — CSV를 `csv.DictReader`로 읽고, 모든 열을 TEXT로 staging에 넣는다. 수치 열은 통과 테이블에 넣을 때 `CAST`한다. 계약 → 담보 → 사건 → 거래 순으로 적재하고, 사건은 `loaded_at, event_date, event_id` 순으로 처리한다.
- [ ] **Step 5: 실행해 통과 확인** → OK. 기존 `tests/test_snapshot.py`도 함께 돌려 통과를 확인한다.
- [ ] **Step 6: 커밋** — `git add sql/schema.sql closing data/fixed20 data/errors docs/fixed20-expected.md tests/test_load.py && git commit -m "feat: 원천 적재와 검사 규칙 목록, 고정 20건과 오류 배치"`

---

### Task 4: 스냅샷, 증감 대사, 재마감, 마감 실행

**Files:**
- Create: `sql/status.sql`, `closing/close.py`, `close.py`
- Create: `results/fixed20/`, `results/fixed20-with-errors/`(CLI 출력, 커밋)
- Test: `tests/test_close.py`

**Interfaces:**
- Consumes: `closing.load.connect, load`
- Produces:
  - `snapshot(db, as_of: date, cutoff: datetime) -> list[StatusRow]`
    - `StatusRow = (policy_id, in_force: bool, paying: bool, monthly_premium_krw: int)`
    - `monthly_premium_krw`는 paying일 때 계약 보험료이고, 아니면 0이다.
    - `sql/status.sql`로 계산한다.
  - `MOVEMENTS = ("opening", "prior_correction", "new", "reinstatement", "surrender", "lapse", "death", "maturity", "paid_up", "closing")`
  - `rollforward(db, prev_close: Close, close: Close) -> dict[str, tuple[int, int]]` — 항목별 (건수, 납입 중 월보험료)
    - `opening`은 `prev_close`의 저장된 스냅샷이다.
    - `prior_correction`은 `snapshot(prev.as_of, close.cutoff) − opening`이다.
    - 나머지 항목은 `(prev.as_of, close.as_of]` 구간에서 `close.cutoff`까지 적재된 사건을 계약별로 시간순 재생해 더한다. 재생은 Python으로 하고 `status.sql`을 쓰지 않는다.
    - `closing`은 `snapshot(close)`이다.
  - `reclose_diff(db, initial: Close, reclose: Close) -> list[(policy_id, initial_in_force, reclose_in_force, initial_premium, reclose_premium, cause_event_ids)]`
  - `run_closes(dataset_dir: Path, extra_batches=()) -> CloseRun`, `write_results(run, out_dir: Path)`
    - 출력 파일은 `close_summary.csv`, `rollforward.csv`, `reclose_diff.csv`, `quarantine.csv`, `snapshot_<close_id>.csv`다.
    - `close_summary.csv`의 열은 `close_id, as_of_date, close_type, cutoff_at, status(확정|보류), source_rows, passed_rows, quarantined_rows, in_force, paying, paying_premium_krw`다. `*_rows`는 cutoff까지 적재된 원천 기준이다. 09번에 넘기는 마감 배치별 건수·보험료·오류 건수가 이 파일이다.
    - `handoff_events.csv`(04·20번용)는 마지막 재마감 cutoff까지 통과한 사건 전체에 계약 속성(`issue_date, birth_date, sex, entry_age, channel, pricing_basis, monthly_premium_krw`)과 `observation_start, observation_end, data_version`을 붙인 것이다. `observation_end`는 2025-06-30이다. `observation_start`는 생성 데이터가 `WINDOW_START`, 고정 20건이 2024-10-01(가정)이다.
  - 스냅샷 규칙
    - `event_date <= as_of`이고 `loaded_at <= cutoff`인 사건만 쓴다.
    - issue가 적용돼야 유지다. surrender·lapse·death·maturity 가운데 마지막 것이 적용되면 소멸이고, 그 뒤에 reinstatement가 있으면 다시 유지다.
    - paid_up이 적용되면 납입 중이 아니다.
    - 같은 날 여러 사건은 `issue < premium < paid_up < reinstatement < lapse < surrender < death < maturity` 순으로 적용한다.
- 증감 공식
  - 건수: `opening + prior_correction + new + reinstatement − surrender − lapse − death − maturity = closing`
  - 보험료: 위 항목에 `− paid_up`을 더한다.
  - 건수에서 `paid_up`은 항상 0이다.

**고정 20건 기대값**(손계산. `docs/fixed20-expected.md`에도 같은 표)

| 마감 | 유지 | 납입 중 | 납입 중 월보험료 | 유지 계약 |
|---|---:|---:|---:|---|
| 2024-12-31 initial·reclose | 14 | 14 | 226,500 | A D E H I J K L M N O P R S |
| 2025-03-31 initial·reclose | 10 | 10 | 170,400 | A B E F L M N O R S |
| 2025-06-30 initial(07-01) | 11 | 10 | 170,400 | A B C E F G J L N R S |
| 2025-06-30 reclose(07-03) | 10 | 9 | 137,800 | A C E F G J N Q R S |

| 증감(건수 / 보험료) | Q1 initial | Q2 initial | Q2 reclose |
|---|---|---|---|
| opening | 14 / 226,500 | 10 / 170,400 | 10 / 170,400 |
| prior_correction | 0 / 0 | −1 / −19,000 (M) | −1 / −19,000 (M) |
| new | +2 / +35,900 (B F) | +2 / +42,000 (C G) | +3 / +50,400 (C G Q) |
| reinstatement | 0 / 0 | +1 / +13,000 (J) | +1 / +13,000 (J) |
| surrender | −2 / −31,000 (H P) | −1 / −11,000 (O) | −2 / −31,000 (O B) |
| lapse | −2 / −27,000 (I J) | 0 / 0 | 0 / 0 |
| death | −1 / −16,000 (K) | 0 / 0 | −1 / −21,000 (L) |
| maturity | −1 / 0 (D) | 0 / 0 | 0 / 0 |
| paid_up | 0 / −18,000 (D) | 0 / −25,000 (E) | 0 / −25,000 (E) |
| closing | 10 / 170,400 | 11 / 170,400 | 10 / 137,800 |

Q1 reclose의 증감은 Q1 initial과 같다.

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_close.py`:
  - `test_fixed20_snapshots`: 위 첫 표의 4행이 유지 계약 목록, 건수, 보험료까지 정확히 맞는다.
  - `test_fixed20_rollforward`
    - 위 둘째 표의 세 열이 정확히 맞는다.
    - 모든 마감에서 공식의 양변이 같다.
  - `test_legacy_three_contract_story`: Q2 initial에서 A·B·C의 납입 중 보험료 합은 60,000이고, Q2 reclose에서 A·C 합은 40,000이다.
  - `test_reclose_diff_explains_changes`: Q2의 `reclose_diff` 정책 ID 집합은 `{B, 000000000012, 000000000017}`이고, 각 행의 `cause_event_ids`가 비어 있지 않다.
  - `test_handoff_has_observation_window`: `handoff_events.csv`의 모든 행에 `observation_start`·`observation_end`가 있고, 행 수가 마지막 재마감까지 통과한 사건 수와 같다.
  - `test_double_coverage_counted_once`: Q2 reclose 스냅샷에서 N의 보험료는 17,900이고, N은 1행이다.
  - `test_cutoff_is_inclusive`: 사건 하나의 `loaded_at`을 cutoff와 정확히 같게 바꿔 적재하면 그 마감에 반영된다.
  - `test_rerun_is_identical`: `run_closes`를 두 번 실행하면 `write_results` 출력 파일이 바이트까지 같다.
  - `test_error_run_status`
    - `run_closes(fixed20, [B-ERR])`에서 Q2 reclose의 status는 `보류`이고 그 외 마감은 `확정`이다.
    - 스냅샷은 정상 실행과 같다.
    - `quarantined_rows == 33`이다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_close -v` → ImportError.
- [ ] **Step 3: 구현** — 위 인터페이스대로 구현한다. `close.py` CLI의 기본 `--out`은 `results/<dataset 폴더명>`이고, `--with`를 주면 `results/<dataset>-with-errors`다.
- [ ] **Step 4: 실행해 통과 확인** — 전체 `python3 -m unittest discover -s tests -v` → OK.
- [ ] **Step 5: 결과 쓰기**
  - `python3 close.py data/fixed20`
  - `python3 close.py data/fixed20 --with data/errors/B-ERR`
- [ ] **Step 6: 커밋** — `git add sql/status.sql closing close.py results tests/test_close.py && git commit -m "feat: 평가일 스냅샷, 증감 대사, 재마감 차이와 마감 실행"`

---

### Task 5: 계약 속성 표본

**Files:**
- Create: `generator/policies.py`
- Test: `tests/test_policies.py`

**Interfaces:**
- Consumes: `params`, `pricing.main_premium`, `pricing.rider_premium`, `calendar.add_months`
- Produces:
  - `@dataclass(frozen=True) Policy`
    - 필드: `policy_id, product_id, group_id, issue_date, birth_date, entry_age, sex, term_months, pay_months, sum_insured_krw, risk_class, channel, payment_method, pricing_basis, rider_sum_insured_krw (0이면 특약 없음), main_premium_krw, rider_premium_krw`
    - 속성: `monthly_premium_krw`(= main + rider), `maturity_date`, `last_due_month`(= pay_months)
  - `sample_policy(rng: random.Random, policy_id: str, issue_date: date) -> Policy`
- 규칙
  - `entry_age`는 정규분포를 [19, 65]에서 자른 뒤 정수로 둔다.
  - 보험기간이 나이 만기(TO60 등)이면 `term_months = (만기나이 − entry_age) × 12`다. 10년 미만이 되는 조합은 보험기간부터 다시 뽑는다.
  - 납입기간은 보험기간보다 길 수 없다. `FULL`은 `pay_months = term_months`다.
  - `birth_date`는 `issue_date`에서 만 나이가 `entry_age`가 되는 날짜 범위에서 고른다.
  - `pricing_basis`: 2024-04-01 이후 판매는 `KIDI10`, 2019-04-01 이후는 `KIDI9`, 그 전은 `KIDI8`이다.

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_policies.py`:
  - `test_deterministic`: 같은 시드 문자열의 `random.Random`이면 같은 `Policy`가 나온다.
  - `test_constraints_hold_for_5000`: 5,000건을 뽑아 모두 다음을 만족한다.
    - 19 ≤ 나이 ≤ 65
    - term ≥ 120개월
    - pay ≤ term
    - 생일과 가입일로 계산한 만 나이 = entry_age
    - rider SI ≤ min(SI, 1억)
    - 보험료는 10의 배수이고 0보다 크다.
  - `test_mix_close_to_params`: 5,000건에서 남성 비중, 채널 비중, 가입금액 비중, 특약 부가율이 각각 목표의 ±3%p 안이다. 평균 나이는 42±1.5다. 자르기와 재추출 때문에 평균이 다소 움직일 수 있으며, 그 범위가 ±1.5다.
  - `test_pricing_basis_boundaries`: 판매일 `2019-03-31`은 KIDI8, `2019-04-01`은 KIDI9, `2024-03-31`은 KIDI9, `2024-04-01`은 KIDI10이다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_policies -v` → ImportError.
- [ ] **Step 3: 구현** — 위 규칙대로 구현한다.
- [ ] **Step 4: 실행해 통과 확인** → OK.
- [ ] **Step 5: 커밋** — `git add generator/policies.py tests/test_policies.py && git commit -m "feat: 공개 통계에 맞춘 정기보험 계약 속성 표본"`

---

### Task 6: 계약별 사건 시뮬레이션

**Files:**
- Create: `generator/simulate.py`
- Test: `tests/test_simulate.py`

**Interfaces:**
- Consumes: `Policy`, `calendar.*`, `lifetable.qx`, `params`
- Produces:
  - `@dataclass(frozen=True) Event(event_id, policy_id, event_type, event_date: date, loaded_at: datetime, cause: str | None)`
  - `@dataclass(frozen=True) Txn(event_id, item, amount_krw: int)`
  - `monthly_death_prob(policy, k: int, month_start: date) -> float`
    - `1 − (1 − qx(month_start.year, sex, attained_age) × ACTUAL_MORTALITY_MULT × select(k) × suicide(k))^(1/12)`
    - `attained_age = entry_age + (k−1)//12`
  - `monthly_lapse_prob(policy, k: int, month_start: date, variant: str) -> float` — variant는 `"control"` 또는 `"shifted"`다.
  - `simulate(policy, seed: str, variant: str) -> SimResult(alive_at_window_start: bool, events: list[Event], txns: list[Txn])`
- 규칙
  - **월 진행과 난수** — k회차 월은 `[due_date(k), due_date(k+1))`다. 가입월부터 `WINDOW_END`까지 진행한다. 매월 `random.Random(f"{seed}:{policy_id}:sim")`에서 정확히 5개(사망, 해지, 종료 종류, 날짜, 재해 여부)를 꺼낸다. 부활 결정은 별도 스트림 `:{policy_id}:reinst`에서 꺼낸다.
  - **납입 완료 전 해지** — lapse 또는 surrender로 갈린다(`LAPSE_SHARE`).
    - lapse: 미납 기일 `D = due_date(k+1)`이고, `event_date = lapse_date(D)`다. D부터 실효일 전까지 수납이 없다.
    - surrender: 그 달 안의 무작위 영업일이다. 이때 surrender_value 거래는 0원이다.
  - **납입 완료 후 해지** — surrender만 있고 거래 행은 없다. 금액 산출은 03번 범위다.
  - **부활** — lapse의 `REINSTATE_RATE`가 실효일로부터 1~12개월 사이 무작위 날짜(≤ `WINDOW_END`)에 reinstatement된다. 미납분은 `D`부터 부활일까지의 납입기일 수 × 월보험료이고 `arrears_premium` 거래로 남긴다. 부활 후 다음 납입기일부터 수납을 다시 시작한다. 부활하지 않은 lapse는 시뮬레이션을 끝낸다.
  - **사망** — 그 달 안의 무작위 날짜다. `cause`는 `ACCIDENT_SHARE`로 accident다. 거래는 `death_benefit = SI`이고, accident이면서 특약이 있으면 `adb_benefit = rider SI`를 더한다.
  - **납입완료·만기** — paid_up은 `due_date(pay_months) + 1일`, maturity는 `maturity_date`이고 거래는 없다.
  - **수납** — 관찰 기간 안에서 납입 중인 각 납입기일에 premium 사건과 거래가 생긴다.
  - **적재 시각**
    - premium, lapse, paid_up, maturity, issue: 사건일 다음 영업일 `BATCH_TIME`
    - surrender: 사건일로부터 0~3영업일 뒤 `10:00`
    - death: 사망일 + `CLAIM_LAG_CDF` 역변환(개월, 구간 선형 보간) × `CLAIM_LAG_SPEED` × 30.4일을 반올림한 날 + 0~3영업일, `10:00`
  - **출력 범위**
    - issue 사건은 항상 낸다.
    - 그 밖의 사건은 `WINDOW_START ≤ event_date ≤ WINDOW_END`이고 `loaded_at ≤ EXTRACT_AT`인 것만 낸다.
    - `alive_at_window_start`는 `WINDOW_START` 전날 유지 중이고 실효 상태가 아님을 뜻한다.
  - **ID** — `event_id`는 `{policy_id}-{seq:04d}`이고, seq는 그 계약 사건의 시간순 번호다.

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_simulate.py`:
  - `test_deterministic`: 같은 policy·seed·variant이면 결과가 같다.
  - `test_variant_identity_outside_shift`: 무작위 계약 2,000건을 control과 shifted로 시뮬레이션한다. 13~24회차 구간이 `SHIFT` 기간과 겹치지 않는 계약은 두 결과의 events와 txns가 같다.
  - `test_event_order_rules`: 2,000건 결과 모두에서 다음이 0건이다.
    - 가입 전 사건
    - 사망·만기 뒤 사건
    - 납입 기간 뒤 premium
    - 부활하지 않은 lapse 뒤 사건
    - `loaded_at.date() < event_date`
  - `test_lapse_and_arrears`: 시드를 바꿔 가며 부활 사례 하나를 찾는다.
    - arrears 금액 = 미납 기일 수 × 월보험료
    - 실효일 = `lapse_date(D)`
  - `test_shift_raises_13_24_lapses`: 2023-07~2024-06 GA 판매 계약 3,000건(합성)에서 shifted의 13~24회차 해지 수가 control보다 많다.
  - `test_rates_match_params`: 아래 두 값이 정확히 같다.
    - `monthly_lapse_prob(p, 15, date(2022,1,1), "control")` = `.026 × 판매연도배수 × 채널배수`
    - 2023-08 GA 13회차에서 shifted 값 = control 값 × 1.6
  - `test_claim_lag_distribution`: `CLAIM_LAG_CDF` 역변환에서 지연 0개월 이하가 약 29%(±3%p, 1만 표본)다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_simulate -v` → ImportError.
- [ ] **Step 3: 구현** — 위 규칙대로 구현한다.
- [ ] **Step 4: 실행해 통과 확인** → OK.
- [ ] **Step 5: 커밋** — `git add generator/simulate.py tests/test_simulate.py && git commit -m "feat: 계약별 사망·해지·실효·부활·만기·수납 사건 시뮬레이션"`

---

### Task 7: 자산 500건과 자본

**Files:**
- Create: `generator/assets.py`
- Test: `tests/test_assets.py`

**Interfaces:**
- Consumes: `params`(이 태스크에서 아래 상수를 추가한다)
- Produces: `build_assets(seed: int) -> AssetData(assets: list[dict], balance_sheet: list[dict], capital_accounts: list[dict])`
  - `assets.csv`: `asset_id, as_of_date_val(평가일), asset_type, currency, rating, hedged(0|1), maturity_date, duration, book_value_krw, fair_value_krw`
  - `balance_sheet.csv`: `as_of_date_val, line_id, line_name, side(asset|liability|equity), amount_krw`
  - `capital_accounts.csv`: `as_of_date_val, account_id, account_name, amount_krw, capital_class(basic|supplementary), deduction(0|1)`
  - 평가일은 2025-03-31과 2025-06-30, 두 개다. `as_of_date_val`은 메타데이터 `as_of_date`와 다른 열이다.
- 추가 상수: `ASSET_MIX`(조사 보고서 "생성기에 쓸 값 — 자산·자본" 표의 금액 비중과 건수 그대로), `RATING_MIX_DOMESTIC`, `RATING_MIX_FOREIGN`, `CURRENCY_MIX`, `HEDGE_RATIO = 0.85`, `INVESTED_ASSETS = 20e12`, `TOTAL_ASSETS = 21e12`, `LIABILITY_RATIO = 0.91`, `SUPPLEMENTARY_SHARE = 0.40`, `RATE_CHANGE_Q2 = -0.0010`(가정)
- 규칙
  - 종류별 금액 합이 `INVESTED_ASSETS × 비중`과 정확히 같다(원 단위 차이는 마지막 종목에 둔다).
  - 종목 금액은 로그정규분포를 정규화해 정한다.
  - 공정가 변동: Q2 공정가 = Q1 공정가 × (1 − duration × `RATE_CHANGE_Q2`). 채권·대출에만 적용하고, 주식·수익증권은 0%다(가정).
  - 회계상 자산 = 부채 + 자본이 두 평가일 모두 정확히 맞는다. 공정가 변동은 기타포괄손익 줄이 흡수한다.
  - 후순위채는 재무상태표의 부채 줄이면서 K-ICS 보완자본 계정이다. 두 값이 같다.
  - 보완자본은 가용자본의 38~42%다. 가용자본은 basic + supplementary − deduction이다.

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_assets.py`:
  - `test_counts_and_weights`
    - 평가일마다 500건이다.
    - 종류별 건수와 금액 비중이 `ASSET_MIX`와 같다(금액은 원 단위까지).
  - `test_balance_sheet_balances`: 두 평가일 모두 자산 합 = 부채 합 + 자본 합이다.
  - `test_subordinated_debt_consistent`: 재무상태표의 후순위채 금액 = 보완자본 계정의 후순위채 금액이다.
  - `test_supplementary_share`: 보완자본 비중이 0.38~0.42다.
  - `test_ratings_and_currency`: 국내채권 등급 비중이 목표의 ±5%p 안이다. 외화자산 통화가 USD·EUR·기타 중 하나다.
  - `test_deterministic`: 같은 seed이면 같은 결과다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_assets -v` → ImportError.
- [ ] **Step 3: 구현** — 위 규칙대로 구현한다.
- [ ] **Step 4: 실행해 통과 확인** → OK.
- [ ] **Step 5: 커밋** — `git add generator tests/test_assets.py && git commit -m "feat: 중형 생보사 축소 모형 자산 500건과 재무상태표·가용자본"`

---

### Task 8: 데이터셋 조립·쓰기와 생성 데이터 마감

**Files:**
- Create: `generator/dataset.py`, `generate.py`
- Create: `data/dev100/`, `data/full1000-control/`, `data/full1000-shifted/`, `data/assets/`, `results/dev100/`, `results/full1000-control/`, `results/full1000-shifted/`(모두 생성물, 커밋)
- Test: `tests/test_dataset.py`

**Interfaces:**
- Consumes: `sample_policy`, `simulate`, `build_assets`, `calendar.standard_closes`, `closing.close.run_closes`
- Produces:
  - `build_dataset(n_pre: int, n_new: int, seed: int, variant: str) -> Dataset`
  - `write_dataset(ds: Dataset, out_dir: Path, data_version: str) -> None` — `closes.csv`를 포함한다(2024-12-31·2025-03-31·2025-06-30의 `standard_closes`).
  - `generate.py`: 아래를 순서대로 만든다.
    - dev100(seed 13100, 45/55, control, `dev100-v1`)
    - full1000-control(seed 13000, 450/550, `full1000-control-v1`)
    - full1000-shifted(seed 13000, 450/550, `full1000-shifted-v1`)
    - assets(seed 13500, `assets-v1`)
    - 그다음 세 계약 데이터셋에 `close.py`를 실행해 `results/`에 쓴다.
- 규칙
  - **관찰 전 계약** — `pre:{j}` 후보마다 판매일을 `[PRODUCT_LAUNCH, WINDOW_START)`에서 균등하게 뽑는다. 속성 시드는 `f"{seed}:pre:{j}"`다. control로 시뮬레이션해 `alive_at_window_start`인 것만 `n_pre`개가 될 때까지 받는다.
  - **관찰 중 계약** — 판매일을 `[WINDOW_START, WINDOW_END]`에서 균등하게 `n_new`개 뽑는다. 속성 시드는 `f"{seed}:new:{j}"`다.
  - **ID 부여** — 받은 계약을 `(issue_date, 후보키)` 순으로 정렬해 `policy_id = f"{i+1:012d}"`를 준다. 시뮬레이션 시드는 ID가 아니라 후보키를 쓴다. 그래야 두 변형의 계약이 같다.
  - **두 변형** — control과 shifted는 계약·담보 파일이 바이트까지 같다.
  - **적재 배치** — 사건 행의 `load_batch_id`와 `as_of_date`는 그 행의 `loaded_at` 날짜에서 만든다.

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_dataset.py`:
  - `test_regeneration_is_byte_identical`: 임시 폴더에 dev100을 다시 생성하면 `data/dev100/`의 모든 파일과 바이트까지 같다.
  - `test_sizes`
    - full1000-control의 계약은 정확히 1,000, dev100은 정확히 100이다.
    - 자산은 평가일마다 500이다.
  - `test_variants_share_contracts`: 두 full1000의 `contracts.csv`와 `coverages.csv`가 같다.
  - `test_generated_data_loads_clean`: 세 데이터셋을 `run_closes`로 돌리면 quarantine이 0이고, 모든 마감이 `확정`이다.
  - `test_generated_rollforward_balances`: 세 데이터셋의 모든 마감에서 증감 공식의 양변이 건수와 보험료 모두 같다.
  - `test_metadata_columns_present`: 모든 원천 CSV에 메타데이터 다섯 열이 있고 빈 값이 없다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_dataset -v` → ImportError.
- [ ] **Step 3: 구현**
  - `generator/dataset.py`와 `generate.py`를 위 인터페이스와 규칙대로 구현한다.
  - `python3 generate.py`를 실행해 `data/`와 `results/`를 쓴다.
- [ ] **Step 4: 실행해 통과 확인** → 전체 테스트가 OK다. 전체 실행 시간을 기록한다(목표 60초 이내).
- [ ] **Step 5: 커밋** — `git add generator/dataset.py generate.py data results tests/test_dataset.py && git commit -m "feat: 100건·1,000건 두 벌·자산 데이터 생성과 마감 결과"`

---

### Task 9: 공개 통계 비교표

**Files:**
- Create: `compare.py`, `results/comparison.md`
- Test: `tests/test_compare.py`

**Interfaces:**
- Consumes: `data/full1000-control/`, `data/full1000-shifted/`, `data/assets/`, `params`, `pricing`, `simulate.monthly_death_prob`, `simulate.monthly_lapse_prob`
- Produces:
  - `binomial_interval(n: int, p: float) -> tuple[float, float]` — 정규근사 95%. n·p가 5 미만이면 정확 이항 분위수를 쓴다.
  - `poisson_interval(mu: float) -> tuple[int, int]` — 95%
  - `build_rows() -> list[CompareRow(item, generated, expected, public_reference, basis_note, verdict(PASS|FAIL|비교불가))]`
  - `write_markdown(rows, path)`

**비교 항목**

| 항목 | 판정 기준 | 공개 참고값 |
|---|---|---|
| 성별, 채널, 가입금액, 특약 부가율 | 목표 비중의 이항 95% 구간 | — |
| 평균 가입나이 | 42 ± 2×표준오차 | — |
| 판매연도 코호트별(2020H2~2024) 건수 기준 P13·P25 | 모형 기대값(계약별 월 해지·사망 확률로 계산)의 이항 95% 구간 | 금감원 공시 유지율(금액 기준·업계 전체, `비교불가` 사유 기재) |
| 사망 건수 | 계약별 월 사망확률 합의 포아송 95% 구간 | 보고서의 기대 사망 1~4건 |
| 보험료 기준점 6개 | ±10% | 한화 e정기 상품요약서 |
| 자산 종류 비중 | 목표 ±0.1%p | 업계 운용자산 구성(파이낸셜뉴스 2025-11-18) |
| shifted − control의 13~24회차 해지 수 | 정보 표시만, 판정하지 않음 | — |

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_compare.py`:
  - `test_intervals`
    - `binomial_interval(1000, 0.6)`이 대략 `(0.5696, 0.6304)`다(±0.001).
    - `poisson_interval(2.0) == (0, 5)`
  - `test_all_rows_have_basis`: 모든 행에서 `basis_note`가 비어 있지 않다. `비교불가`인 행은 사유를 적었다.
  - `test_generated_data_passes`: 현재 데이터로 `build_rows()`를 돌리면 FAIL 행이 없다.
  - `test_markdown_written`: `results/comparison.md`에 모든 항목 이름이 있다. 맨 위에 "1,000건은 표본이 작아 구간 판정" 문장이 있다.
- [ ] **Step 2: 실행해 실패 확인** — `python3 -m unittest tests.test_compare -v` → ImportError.
- [ ] **Step 3: 구현** — 위 인터페이스와 비교 항목대로 구현하고, `python3 compare.py`를 실행해 `results/comparison.md`를 쓴다. FAIL이 나오면 생성기 매개변수를 고쳐서 통과시키지 말고 원인을 보고한다.
- [ ] **Step 4: 실행해 통과 확인** → OK.
- [ ] **Step 5: 커밋** — `git add compare.py results/comparison.md tests/test_compare.py && git commit -m "feat: 생성 데이터와 공개 통계 비교표"`

---

### Task 10: 데이터 사전, README·명세 갱신, 최종 점검

**Files:**
- Create: `docs/data-dictionary.md`
- Modify: `README.md`, `warehouse.md`, `AGENTS.md`(실행 명령 한 줄 추가만)
- Test: `tests/test_docs.py`

- [ ] **Step 1: 실패하는 테스트 작성** — `tests/test_docs.py`:
  - `test_dictionary_covers_all_columns`: 모든 원천 CSV(fixed20, B-ERR, dev100, full1000 두 벌, assets)의 모든 열 이름이 `docs/data-dictionary.md`에 있다.
  - `test_dictionary_labels_every_param`: `params.py`의 대문자 상수 이름이 모두 사전에 있고, 각 줄에 `관측`, `계산`, `가정` 중 하나가 있다.
  - `test_readme_completion_criteria`: README의 완료 기준 두 줄이 `- [x]`로 바뀌었다. 각 줄 아래에 재현 명령, 증빙 경로, 남은 한계가 있다.
  - `test_local_links_stay_inside`: README·warehouse.md·docs의 상대 링크가 모두 존재하고 이 폴더 안을 가리킨다. 상위 `tests/test_workspace.py`와 같은 규칙이다.
- [ ] **Step 2: 실행해 실패 확인** → FAIL.
- [ ] **Step 3: 작성**
  - 데이터 사전에는 테이블·열별로 의미, 단위, 키, 결측 규칙, 근거 구분을 적는다. 다음 한계도 함께 적는다.
    - 1,000건과 회사 규모 자산의 규모 차이
    - 가격 기초 라벨은 금액을 바꾸지 않음
    - 관찰 전 이력은 왼쪽에서 잘림
    - 납입 후 해약환급금은 미산출
    - 사망 보고 지연은 해외 분포를 씀
  - README에는 다음을 넣는다.
    - 상단 상태 줄 갱신(표본 실행 가능 → 첫 결산 범위 구현)
    - 로컬 실행 예제에 `python3 generate.py`, `python3 close.py data/fixed20`, `python3 compare.py` 추가
    - 완료 기준 체크와 증빙(`results/`, `docs/fixed20-expected.md`, `results/comparison.md`)
    - 남은 범위(SQL Server, 10만 건 부하 시험, 다른 상품)
  - 기존 `run.py` 예제 출력은 그대로 둔다.
  - warehouse.md에는 "SQLite 예제는 날짜 경계와 보험료만 검증한다" 문단을 현재 범위로 고친다.
- [ ] **Step 4: 전체 점검**
  - `python3 -m unittest discover -s tests -v` → OK
  - `python3 run.py` → 기존 두 줄 출력과 같다.
  - `cd .. && make check` → OK
  - `python3 generate.py`를 다시 실행한 뒤 `git status --short`에 변경이 없다(재현성).
- [ ] **Step 5: 커밋** — `git add docs README.md warehouse.md AGENTS.md tests/test_docs.py && git commit -m "docs: 데이터 사전과 13번 완료 기준 증빙"`
