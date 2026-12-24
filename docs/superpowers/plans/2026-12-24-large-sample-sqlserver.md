# 13번 한계 고치기 — 10만 건 표본, 이력 규칙, SQL Server 마감 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 해지율 변화와 사망을 볼 수 있는 10만 건 표본 한 쌍을 만들고, 불가능한 이력과 빈 배치를 걸러 내고, 같은 마감을 SQL Server의 T-SQL로도 구현해 결과가 바이트까지 같은지 대조한다.

**Architecture:** 기존 Python 생성기와 SQLite 마감은 그대로 두고 큰 파일을 한 줄씩 처리하게 고친다. SQL Server 쪽은 `sqlserver/*.sql`(스키마 `src`→`clean`→`calc`→`report`)과 실행 도구 `sqlserver.py`로 따로 구현한다. 두 엔진이 만든 결과 CSV를 비교한다.

**Tech Stack:** Python 3.10+ 표준 라이브러리, SQLite, SQL Server 2022 Developer(Docker 컨테이너, `sqlcmd`·`bcp`는 컨테이너 안의 것).

**Spec:** [docs/2026-12-24-large-sample-sqlserver-design.md](../../2026-12-24-large-sample-sqlserver-design.md)

## Global Constraints

- 작업 폴더 `/home/shannon/__dev/actuary-project/13-actuarial-data-warehouse`, 브랜치 `large-sample-sqlserver`. 태스크마다 커밋한다. **푸시하지 않는다.** 커밋 메시지는 한국어이고 끝에 `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`을 붙인다.
- 기본 실행은 Python 3.10+ 표준 라이브러리와 SQLite만 쓴다. Python 패키지를 설치하지 않는다. 무료 도구만 쓴다.
- `data/sample.sql`, `sql/snapshot.sql`, `run.py`, `tests/test_snapshot.py`를 바꾸지 않는다. `cd .. && make check`가 계속 통과한다.
- 이미 커밋된 `data/`와 `results/`의 파일은 1바이트도 바뀌지 않는다(새 파일 추가만 허용). `git diff 13ebf32 --stat -- data results`에 수정·삭제가 없어야 한다.
- **납품 시드 13200으로는 태스크 4 전에 아무것도 만들지 않는다.** 그 전의 시험에는 990000 이상의 시드를 쓴다. 결과를 본 뒤 시드, 계약 수, `generator/params.py`, 판정 기준을 바꾸지 않는다.
- 10만 건의 원천과 계약별 결과는 `var/` 아래에만 두고 커밋하지 않는다. 비밀번호도 `var/`에만 두며 출력·로그·커밋에 넣지 않는다.
- 다른 컨테이너(`bus-*`)와 이미지는 건드리지 않는다. 컨테이너 포트를 열지 않는다.
- 생성·적재·마감·비교 각 단계의 Python 최대 메모리(RSS)는 10만 건에서 4GB 이하다.
- 주석·문서·오류 문구는 기존 코드처럼 쉬운 한국어로 쓴다. 시험 명령은 `python3 -m unittest discover -s tests`다.

## Review Focus

1. 정상 이력이 뒤바뀐 순서로 적재됨(부활이 실효보다 먼저) → 부활은 격리, 나중에 온 실효는 통과, 마감은 `보류`. (태스크 1)
2. 납입기일이 끝난 뒤 부활해 같은 날 납입완료와 부활이 함께 옴 → 두 행 모두 통과. (태스크 1)
3. 서로 다른 계약이 같은 사건 번호로 엮이고 앞 행의 격리가 뒤 행을 살리거나 죽임 → 두 엔진의 결과가 같음. (태스크 5)
4. `sqlserver.py`를 서버가 꺼진 채, 또는 Docker가 없는 컴퓨터에서 실행 → 무엇을 해야 하는지 한 줄로 알리고 종료 코드 1. (태스크 5)
5. `compare.py --large`나 해시 확인을 10만 건을 만들지 않은 상태에서 실행 → `python3 generate.py --large`를 먼저 하라고 알리고 종료 코드 1. 기존 비교표는 그대로. (태스크 3)

---

### Task 1: 불가능한 이력 규칙 3개, 빈 추가 배치, 시연 배치 B-HIST

**Files:**
- Modify: `closing/load.py`, `tests/test_load.py`, `docs/data-dictionary.md`
- Create: `data/errors/B-HIST/events.csv`, `results/fixed20-with-history-errors/*`
- Modify: `tests/test_dataset.py`(`test_committed_results_are_current`에 새 결과 추가), `tests/test_docs.py`(`SOURCE_DIRS`에 `errors/B-HIST` 추가)

**Interfaces:**
- Produces: `RULES`가 12개다. 기존 9개의 순서와 내용은 그대로이고 뒤에 `event_after_termination`, `reinstatement_without_lapse`, `event_while_lapsed`가 이 순서로 붙는다. 사유 문구는 차례로 `해약·만기 후 사건`, `실효 없는 부활`, `실효 중 사건`이다.

규칙의 뜻(모두 `events` 대상, 통과한 행만 본다):

- `event_after_termination`: 같은 계약의 통과한 `surrender`·`maturity` 가운데 `event_date`가 이 행의 `event_date`보다 앞선 것이 있다.
- **실효 상태** = 같은 계약의 통과한 `lapse`·`reinstatement` 가운데 `event_date`가 이 행보다 앞선 것을 `(event_date, 같은 날 순위, event_id)`로 정렬했을 때 마지막이 `lapse`다. 같은 날 순위는 `SAME_DAY_ORDER`대로 부활 < 실효다.
- `reinstatement_without_lapse`: `reinstatement`인데 실효 상태가 아니다.
- `event_while_lapsed`: `reinstatement`도 `paid_up`도 아닌데 실효 상태다.

`data/errors/B-HIST/events.csv`는 12행이다. 모두 `loaded_at`·`created_at` = `2025-07-02T12:00:00+09:00`, `as_of_date` = `2025-07-02`, `source_system` = `PAS`, `load_batch_id` = `B-HIST`, `data_version` = `B-HIST-v1`이다. `event_id`는 `{policy_id}-91NN`이고 계약 안에서 9101부터 날짜순이다. 파일은 `event_id` 순이다.

| 계약 | 사건 | 날짜 | 기대 |
|---|---|---|---|
| 000000000004 | reinstatement | 2025-05-15 | event_after_termination |
| 000000000008 | premium | 2025-02-20 | 통과(해약과 같은 날) |
| 000000000008 | reinstatement | 2025-04-10 | event_after_termination |
| 000000000009 | premium | 2025-03-10 | event_while_lapsed |
| 000000000009 | reinstatement | 2025-06-15 | 통과(정상 부활) |
| 000000000009 | premium | 2025-06-20 | 통과(부활 뒤) |
| 000000000010 | premium | 2025-04-05 | event_while_lapsed |
| 000000000010 | surrender | 2025-04-20 | event_while_lapsed |
| 000000000010 | premium | 2025-06-05 | 통과(부활 뒤) |
| 000000000010 | reinstatement | 2025-06-10 | reinstatement_without_lapse |
| 000000000014 | reinstatement | 2025-04-17 | reinstatement_without_lapse |
| 000000000016 | lapse | 2025-05-01 | event_after_termination |

- [ ] **Step 1: 실패하는 시험을 쓴다** (`tests/test_load.py`)
  - `RULE_ORDER` 끝에 새 규칙 3개를 더한다.
  - `test_history_batch_quarantine`: `fixed20` + B-HIST의 `{event_id: rule}`이 위 표와 정확히 같다(격리 8행, 통과 4행).
  - `test_history_batch_close`: 2025-06-30 재마감이 `보류`, 원천 91, 통과 83, 격리 8, 유지 11, 납입 중 10, 보험료 151,800원이다. 000000000009의 재마감 차이 원인에 그 부활 사건 ID가 있다.
  - `test_paid_up_with_same_day_reinstatement_passes`: 실효 상태인 계약에 같은 적재 시각·같은 날의 `paid_up`(앞 번호)과 `reinstatement`(뒤 번호)를 넣으면 격리 0행이다.
  - `test_out_of_order_reinstatement_is_held`: 부활이 실효보다 먼저 적재되면 부활은 `reinstatement_without_lapse`로 격리되고 실효는 통과한다.
  - `test_same_day_rank_of_lapse_and_reinstatement`: 같은 날 부활과 실효가 모두 통과한 계약의 뒤 날짜 보험료는 `event_while_lapsed`다.
  - `test_header_only_files`(기존)를 넓힌다: 추가 배치의 원천 CSV 4종 각각이 제목 줄뿐이면 `InputError`이고 문구에 그 파일 경로와 `데이터 행이 없다`가 있다. 데이터가 있는 `events.csv`와 제목뿐인 `transactions.csv`가 같이 와도 멈춘다. 데이터셋의 빈 `transactions.csv`는 계속 허용한다.
- [ ] **Step 2: 실패를 확인한다** — `python3 -m unittest tests.test_load`
- [ ] **Step 3: 규칙과 빈 배치 검사를 구현한다.** `load()`의 `needs_rows`는 추가 배치에서 항상 참이다. 규칙은 `RULES`에 SQL 조건으로만 추가하고 적재 코드에 규칙 이름을 넣지 않는다. 두 규칙이 쓰는 실효 상태 조건은 한 번만 적는다. 모듈과 `load()`의 설명을 고친다.
- [ ] **Step 4: 결과를 만든다** — `python3 close.py data/fixed20 --with data/errors/B-HIST --out results/fixed20-with-history-errors`
- [ ] **Step 5: 데이터 사전을 고친다.** 폴더 표, 규칙 표(B-ERR과 B-HIST의 격리 행 수 열), 멈추는 조건(빈 추가 배치). 한계 세 가지: 순서가 뒤바뀌어 도착한 정상 부활도 격리된다, 실효 중의 잘못된 납입완료는 걸러 내지 못한다, 실효 중 사망은 사람이 확인하도록 격리한다.
- [ ] **Step 6: 전체 시험과 불변 확인** — 전체 시험 통과, `git diff 13ebf32 --stat -- data results`에 새 파일만 있다.
- [ ] **Step 7: 커밋** — `feat: 불가능한 이력을 격리하고 빈 추가 배치를 막는다`

### Task 2: 큰 표본을 한 줄씩 만들고 적재하기

**Files:**
- Modify: `generator/dataset.py`, `generator/policies.py`(필요하면), `generate.py`, `closing/load.py`, `closing/close.py`
- Test: `tests/test_dataset.py`, `tests/test_load.py`

**Interfaces:**
- Produces:
  - `generator.dataset.iter_dataset(n_pre, n_new, seed, variant)` — 계약 번호 순으로 `(Policy, [Event], [Txn])`를 내준다. `build_dataset`은 이것을 모아 지금과 같은 `Dataset`을 돌려준다.
  - `generator.dataset.write_dataset(ds, out_dir, data_version)` — `Dataset`과 `iter_dataset`의 결과를 모두 받는다. 파일 내용은 지금과 같다.
  - `generate.LARGE_DATASETS = (("full100k-control", 45_000, 55_000, 13200, "control", "full100k-control-v1"), ("full100k-shifted", 45_000, 55_000, 13200, "shifted", "full100k-shifted-v1"))`
  - `generate.write_large(datasets, data_dir, results_dir)`와 명령 `python3 generate.py --large`(`var/data/<이름>`, `var/results/<이름>`에 쓴다). 옵션이 없으면 지금과 같다.
  - `closing.load.connect()`는 디스크로 넘칠 수 있는 임시 DB(`sqlite3.connect("")`)를 연다.

- [ ] **Step 1: 실패하는 시험을 쓴다**
  - `test_streamed_files_equal_built_files`: 시드 990010, (45, 55), 두 변형에서 `iter_dataset`을 바로 쓴 파일과 `build_dataset`을 쓴 파일이 바이트까지 같다.
  - `test_large_definition`: `LARGE_DATASETS`가 위 값과 같다. 생성은 하지 않는다.
  - `test_write_large_uses_given_folders`: 작은 정의(시드 990011, 9건·11건)로 `write_large`를 부르면 준 폴더에만 원천 5개와 마감 결과가 생긴다.
  - `test_failed_load_leaves_no_rows`: 파일 끝쪽 행이 잘못되어 `InputError`가 나면 모든 테이블이 0행이다(한 줄씩 읽어도 지금의 약속을 지킨다). 이미 같은 시험이 있으면 끝쪽 행으로 넓힌다.
- [ ] **Step 2: 실패를 확인한다**
- [ ] **Step 3: 구현한다.** CSV 읽기와 `_process`의 원천 조회를 목록으로 모으지 않는다. 같은 연결에서 읽으면서 다른 테이블에 쓰는 것이 안전한지 확인한다. 사건 인계처럼 결과가 목록이어야 하는 곳은 메모리 한도 안이면 그대로 둔다.
- [ ] **Step 4: 납품하지 않는 시드로 10만 건을 시험한다.** 스크래치 폴더에 시드 990002로 (45,000, 55,000) 두 변형을 만들고 마감한다. 다음을 보고서에 적는다: 단계별 시간과 최대 RSS(`resource.getrusage` 또는 `/usr/bin/time -v`), 격리 행 수(**0이어야 한다**), 같은 날 부활·납입완료가 함께 있는 계약 수. 시험 데이터는 태스크 3에서 다시 쓰도록 남겨 두고 경로를 적는다.
- [ ] **Step 5: 전체 시험 통과, 커밋된 데이터 불변 확인, 커밋** — `feat: 10만 건도 한 줄씩 만들고 적재한다`

### Task 3: 계약 수와 상관없이 작동하는 비교표

**Files:**
- Modify: `compare.py`, `tests/test_compare.py`

**Interfaces:**
- Consumes: 태스크 2의 `var/data/full100k-*` 폴더 이름과 시험 데이터 경로
- Produces:
  - `compare.build_rows(control_dir=DATA / "full1000-control", shifted_dir=DATA / "full1000-shifted") -> list[CompareRow]`
  - `compare.shift_power(control_mean: float, shifted_mean: float) -> float` — `z = (변화 − 대조) / sqrt(변화 + 대조)`, 유의수준 5% 양쪽, `Φ(z − 1.959964)`
  - 명령 `python3 compare.py --large` → `results/comparison-100k.md`

판정 규칙(설계 5.4절, 바꾸지 않는다): `shift_power(합계 기대값) >= 0.80`이면 (1) 대조 합계, (2) 변화 합계를 정규근사 구간으로 판정하고 두 행을 본페로니 조정의 행 수에 넣는다. (3) `(변화 실제 − 대조 기대) / 대조 표준편차 >= 3`이면 PASS인 "변화 감지" 행을 더한다. 0.80 미만이면 지금과 같은 표시다. 칸별(채널·연도) 네 행은 언제나 정보 표시다. 변화 합계의 표준편차는 대조와 같은 방식(계약마다 베르누이)으로 계산한다.

- [ ] **Step 1: 실패하는 시험을 쓴다**
  - `test_small_table_is_byte_identical`: `build_rows()`를 임시 파일에 쓴 결과가 커밋된 `results/comparison.md`와 바이트까지 같다.
  - `test_exact_quantiles_for_large_n`: `binomial_interval(55_000, 0.00005)`가 오류 없이 끝나고, 같은 평균의 `poisson_interval(2.75)` ÷ 55,000과 양 끝이 1건 이내로 같다. `n = 1000, p = 0.002`에서는 `math.comb`로 직접 계산한 기준값과 정확히 같다.
  - `test_shift_power`: (30.3, 40.4) → 0.22~0.23, (182, 243) → 0.83~0.85, (3029, 4044) → 0.999 초과.
  - `test_shift_is_judged_only_with_power`: 작은 가짜 기대값·실제값으로 판정이 켜지고 꺼지는 경계, 감지 z가 2.99면 FAIL, 3이면 PASS.
  - `test_large_table_has_no_small_sample_claims`: 다른 건수의 표본으로 만든 문서에 `1,000건`, `550건`, `450건`, `13000`, `몇 건뿐`이 없고 실제 건수가 있다.
  - `test_large_needs_data`: 데이터가 없으면 종료 코드 1, 문구에 `python3 generate.py --large`, 결과 파일은 만들지 않는다.
- [ ] **Step 2: 실패를 확인한다**
- [ ] **Step 3: 구현한다.** 건수·폴더 이름은 데이터에서 얻는다. 시드 13000 점검 문단과 "실제로 늘어난 종료 수가 작다" 문단은 1,000건 표본에만 붙인다. 큰 표본의 사망 절에는 볼 수 있는 것(전체 수준, 남녀 같은 큰 구분)과 볼 수 없는 것(나이별 사망률)을 적는다. 문장은 결과값에 따라 거짓이 되지 않아야 한다. 사건 파일은 한 줄씩 읽는다.
- [ ] **Step 4: 태스크 2의 시험 데이터(시드 990002)로 돌려 시간·최대 메모리·판정 수를 보고서에 적는다.** 결과는 스크래치에 쓴다. FAIL이 나오면 규칙을 바꾸지 말고 보고한다.
- [ ] **Step 5: 전체 시험 통과, 커밋** — `feat: 비교표가 계약 수와 상관없이 작동하고 큰 표본에서는 해지율 변화를 판정한다`

### Task 4: 납품용 10만 건 한 쌍

**Files:**
- Create: `data/full100k.sha256`, `results/full100k-control/{close_summary,rollforward,reclose_diff,quarantine}.csv`, `results/full100k-shifted/`(같은 4개), `results/comparison-100k.md`, `tests/test_large.py`
- Modify: `generate.py`(요약 4개와 해시 쓰기), `docs/data-dictionary.md`

**Interfaces:**
- Consumes: `generate.LARGE_DATASETS`, `generate.write_large`, `compare.py --large`
- Produces: `python3 generate.py --large`가 `var/`에 전체를 쓰고, 위 요약 4개를 `results/full100k-*/`에 복사하고, `data/full100k.sha256`을 쓴다. 해시 파일은 저장소 맨 위에서 `sha256sum -c data/full100k.sha256`으로 확인된다(경로 `var/data/full100k-control/contracts.csv` 등 10행, 경로순).

- [ ] **Step 1: 실패하는 시험을 쓴다** (`tests/test_large.py`)
  - 늘 도는 시험: 해시 파일이 10행이고 형식이 맞다. 두 표본 모두 마감 6건이 `확정`, 격리 0행이고 원천 = 통과 + 격리다. 증감 공식이 건수와 보험료에서 맞고 직전 기말 = 다음 기초다. 두 표본의 계약·담보 해시는 `data_version`이 달라 서로 다르다는 점만 확인한다. 비교표의 건수가 100,000이다.
  - 환경변수 `ACTUARY_LARGE=1`일 때만 도는 시험: 임시 폴더에 다시 만들어 해시와 요약 4개가 커밋된 것과 같다. 꺼져 있으면 이유와 함께 건너뛴다.
- [ ] **Step 2: `python3 generate.py --large`, `python3 compare.py --large`를 한 번 실행한다.** 결과를 본 뒤 시드·기준을 바꾸지 않는다. FAIL이 있으면 그대로 두고 보고서에 원인 조사를 적는다.
- [ ] **Step 3: 데이터 사전에 10만 건을 적는다.** 폴더 표(실제 건수), 다시 만드는 법, 04번이 쓸 사건 인계 파일의 위치(`var/results/full100k-*/handoff_events.csv`), 회차별 종료·노출 예시는 1,000건 값임을 밝힘, 사망과 해지 변화로 볼 수 있는 것과 없는 것. `tests/test_docs.py`가 통과해야 한다.
- [ ] **Step 4: `ACTUARY_LARGE=1`로 `tests.test_large`를 돌려 다시 만든 결과가 같은지 확인한다**
- [ ] **Step 5: 전체 시험 통과, 커밋** — `feat: 10만 건 대조·변화 표본의 해시와 마감 요약, 비교표를 더한다`

### Task 5: SQL Server 적재와 격리

**Files:**
- Create: `sqlserver.py`, `sqlserver/01_schema.sql`, `sqlserver/02_load.sql`, `sqlserver/03_quarantine.sql`, `tests/test_sqlserver.py`

**Interfaces:**
- Produces:
  - 명령 `python3 sqlserver.py up --accept-eula | down`. 컨테이너 이름은 `actuary-warehouse-mssql`, 이미지 `mcr.microsoft.com/mssql/server@sha256:aa8b3d8c1fcfbc2613c30c9f47df4cdb83cca7d1af3793809be23d9268dc8aff`, `MSSQL_PID=Developer`, 메모리 6GB, 포트 없음. 비밀번호는 `var/mssql.env`(권한 600, `--env-file`)에만 둔다.
  - `sqlserver.load_dataset(dataset_dir: Path, extra_batches: Sequence[Path]) -> str` — 실행 이름마다 데이터베이스를 지우고 새로 만들어 적재·격리까지 하고 데이터베이스 이름을 돌려준다. 입력이 잘못되면 `sqlserver.ServerInputError`를 낸다.
  - `sqlserver.query(database: str, sql: str) -> list[list[str]]` — 시험과 태스크 6이 쓴다.
  - `sqlserver.is_up() -> bool`
  - 테이블: `src.<원천>`(처리 순서 열 포함, 모두 문자열), `clean.<원천>`, `clean.resends`, `clean.quarantine`, `clean.rules`(이름·대상·순서·사유 12행), `clean.closes`

설계 5.5절의 격리 방법을 따른다. (1) 모두 통과했다고 치고 위반이 없는 묶음(계약 번호·사건 키로 이어진 행)은 전부 통과. (2) 위반이 있는 묶음은 처리 순서대로 한 순번씩 확정한다. 커서를 쓰지 않는다. 묶음은 이어짐이 더 늘지 않을 때까지 넓힌다.

앞선 시험에서 확인한 사실: 데이터 폴더를 마운트하면 권한 때문에 못 읽으므로 `docker cp`로 넣는다. `BULK INSERT ... WITH (FORMAT='CSV', FIRSTROW=2, ROWTERMINATOR='0x0a')`는 된다. 빈 칸은 NULL로 들어온다. `STRING_ESCAPE`는 `/`를 `\/`로 바꾼다. 데이터베이스를 만들 때 `COLLATE Latin1_General_100_BIN2_UTF8`을 준다.

- [ ] **Step 1: 실패하는 시험을 쓴다** (`tests/test_sqlserver.py`; 서버가 꺼져 있으면 `python3 sqlserver.py up --accept-eula`를 알려 주며 건너뛴다. 서버 없이 도는 시험은 따로 둔다)
  - 서버 없이: `up`에 `--accept-eula`가 없으면 컨테이너를 만들지 않고 종료 코드 1과 사용권 안내. Docker 명령이 없거나 서버가 꺼졌을 때 `close`가 한 줄 안내와 종료 코드 1.
  - `test_rules_match_registry`: `clean.rules`의 이름·대상·순서·사유가 `closing.load.RULES`와 같다.
  - `test_same_quarantine`: `fixed20`, `+B-ERR`, `+B-HIST`, `+B-ERR +B-HIST`에서 통과 테이블·재전송·격리 목록(`raw_json` 포함)이 SQLite와 행까지 같다.
  - `test_linked_quarantine_counterexample`: 계약 P의 실효가 `loaded_before_event`로 격리되고, 그 뒤 P의 부활(사건 번호 X)도 격리되고, 나중에 온 계약 Q의 정상 사건(번호 X)은 통과한다. 두 엔진이 같다.
  - `test_random_error_batches_agree`: 고정 시드로 만든 작은 오류 배치 30개 이상(계약·사건 번호를 일부러 겹치고, 실효·부활·해약·사망·만기 순서를 섞고, 빈 종류·앞자리 0 누락·적재일 역전·재전송을 넣음)을 `fixed20`에 붙여 두 엔진의 결과가 같다. 12개 규칙이 모두 한 번 이상 걸렸는지도 확인한다. 배치마다 데이터베이스를 새로 만들면 느리므로 걸린 시간을 재고 개수를 정한다.
  - `test_same_inputs_stop`: 설계 5.5절의 멈추는 조건마다 두 엔진이 모두 멈춘다. `tests/test_load.py`의 `InputTests`가 다루는 경우를 포함한다. SQLite가 받아들이는 값(예: 앞에 0이 붙은 숫자)은 여기서도 받아들인다.
- [ ] **Step 2: 실패를 확인한다**
- [ ] **Step 3: 구현한다.** T-SQL은 `sqlserver/*.sql`에 두고 `sqlserver.py`는 파일 복사, 실행, 오류 전달만 한다. 규칙 판단을 Python에서 하지 않는다. 폴더 이름·경로를 SQL에 그대로 이어 붙이지 않는다(컨테이너 안에서는 정해진 이름만 쓴다). `down`은 이 이름의 컨테이너만 지운다.
- [ ] **Step 4: 시드 990002의 10만 건을 적재해 시간과 행 수를 보고서에 적는다**
- [ ] **Step 5: 서버를 켠 채와 끈 채로 전체 시험 통과, 비밀번호가 `git grep`과 출력에 없는지 확인, 커밋** — `feat: SQL Server에서 원천 적재와 격리를 T-SQL로 구현한다`

### Task 6: SQL Server 마감, 보고, 대조

**Files:**
- Create: `sqlserver/04_close.sql`, `sqlserver/05_report.sql`
- Modify: `sqlserver.py`, `tests/test_sqlserver.py`

**Interfaces:**
- Consumes: 태스크 5의 테이블과 함수
- Produces:
  - 명령 `python3 sqlserver.py close <데이터셋> [--with <배치>]... [--out <폴더>]`(기본 `var/sqlserver/<실행 이름>`), `python3 sqlserver.py verify <데이터셋> [--with <배치>]...`
  - `sqlserver.close_dataset(dataset_dir, extra_batches, out_dir) -> dict[str, float]` — 단계별 초(복사, 적재, 격리, 마감, 내보내기)
  - `sqlserver.verify(dataset_dir, extra_batches) -> list[str]` — 다른 파일의 이름과 첫 차이. 같으면 빈 목록
  - `calc.snapshots`, `calc.rollforward`, `calc.reclose_diff`, `report.*` 뷰(결과 CSV와 같은 열과 순서)

지킬 뜻은 `closing/close.py`와 `sql/status.sql`이 정한다. 증감은 스냅샷의 차이로 구하지 않고 기간 중 사건에서 계산한다(`_replay`와 같은 뜻: 이미 유지 중인 계약의 부활, 이미 끝난 계약의 종료는 세지 않는다). 증감 공식이 맞지 않으면 오류로 멈춘다. 이미 있는 마감본을 다시 만들려 하면 저장된 것을 그대로 둔다.

- [ ] **Step 1: 실패하는 시험을 쓴다**
  - `test_results_are_byte_identical`: `fixed20`, `+B-ERR`, `+B-HIST`, `dev100`에서 `write_results`가 쓴 모든 파일과 SQL Server가 쓴 파일이 이름과 바이트까지 같다.
  - `test_fixed20_hand_calculated_values`: 2025-06-30 1차 11건·170,400원, 재마감 10건·137,800원을 SQL Server에서 직접 확인한다(SQLite와의 비교가 아니라 손계산값).
  - `test_random_histories_close_the_same`: 태스크 5의 무작위 배치 일부로 마감 결과까지 같다.
  - `test_snapshot_is_not_rebuilt`: 마감 뒤 사건을 더 넣고 마감 프로시저를 다시 불러도 저장된 마감본이 그대로다.
  - `test_verify_reports_difference`: 결과 파일 하나를 바꾸면 `verify`의 비교 함수가 그 파일 이름을 알린다. 명령의 종료 코드는 1이다.
  - `test_unbalanced_rollforward_stops`: 증감과 기말이 어긋나면 오류로 멈춘다.
- [ ] **Step 2: 실패를 확인한다**
- [ ] **Step 3: 구현한다**
- [ ] **Step 4: 1,000건 두 벌과 시드 990002의 10만 건으로 `verify`를 돌려 결과와 시간을 보고서에 적는다.** 다르면 원인을 찾아 고친다. 결과를 옮겨 맞추지 않는다.
- [ ] **Step 5: 전체 시험 통과, 커밋** — `feat: SQL Server에서 마감하고 SQLite 결과와 바이트까지 대조한다`

### Task 7: 전체 대조, 시간 기록, 문서

**Files:**
- Create: `docs/performance.md`
- Modify: `README.md`, `warehouse.md`, `docs/data-dictionary.md`, `docs/2026-12-23-synthetic-term-life-design.md`(비목표에 "2026-12-24 설계에서 만들었다"는 메모), `tests/test_docs.py`

- [ ] **Step 1: `verify`를 설계 5.5절의 대조 범위 8가지 모두에 실행한다.** 납품 10만 건 두 벌을 포함한다. 결과를 보고서에 그대로 적는다.
- [ ] **Step 2: `docs/performance.md`를 쓴다.** 설계 5.6절의 항목과 대조 결과 표. 한 번 잰 값, 두 제품의 우열이 아님, 명세의 부하 시험을 마친 것이 아님을 밝힌다.
- [ ] **Step 3: README와 명세를 고친다.** 첫 화면의 상태 문구, SQL Server 실행 예제(`up --accept-eula` → `verify data/fixed20` → `down`, Developer Edition은 개발·시험 전용), 10만 건 만드는 법과 필요한 디스크·시간, 규칙 12개와 B-HIST 예제, 비교표 결과(10만 건 판정 수를 실제 값으로), 완료 기준의 한계, 남은 범위에서 끝난 것 빼기. 한 일보다 크게 쓰지 않는다.
- [ ] **Step 4: 문서 시험을 넓힌다.** README에 적은 명령의 파일이 있는지, 문서의 10만 건 숫자(유지 건수·보험료·사망·종료 수·판정 수)가 커밋된 결과와 같은지 검사한다.
- [ ] **Step 5: 전체 시험과 `cd .. && make check` 통과, 불변 확인, 커밋** — `docs: 10만 건 표본과 SQL Server 마감의 실행 방법과 한계를 적는다`
