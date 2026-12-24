# 13. 계리 데이터웨어하우스

[독립 개발 명세](warehouse.md) · [데이터 사전](docs/data-dictionary.md) · [엔진 대조와 실행 시간](docs/performance.md) · [작업 원칙](AGENTS.md)

보험 계약 원장에서 분기 말에 남은 계약과 월보험료를 다시 계산하고, 마감 뒤에 늦게 들어온 사건이 그 숫자를 얼마나 바꿨는지 계약 단위로 설명한다.

**같은 계약 마감을 SQLite와 SQL Server로 따로 구현해 결과를 대조했다 · 모델 입력 연결과 대량 부하 시험은 남은 범위** · 계리 IT, 계리분석, 결산 데이터 관리

**같은 평가일과 가정 버전을 선택하면 과거 결산 데이터를 다시 만들 수 있는가?** 계약 상태와 보험료는 다시 만들 수 있다. 가정 버전을 골라 평가 결과까지 잇는 부분은 아직 없다.

## 확인한 것과 그 한계

**마감**은 평가일(분기 말)의 계약 상태를 확정하는 일이고, **재마감**은 그 뒤에 들어온 사건까지 반영해 같은 평가일을 다시 확정하는 일이다. 데이터는 모두 합성이며 실제 계약자나 회사의 자료는 없다.

| 한 일 | 확인한 결과 | 한계 |
|---|---|---|
| 분기 말 계약 재구성 | 계약 10만 건에서 2025년 6월 말 유지 계약 63,101건, 월보험료 2,620,319,640원. 기초에 증감을 더하면 기말과 맞는다 | 손으로 검산한 것은 고정 표본 20건이다 |
| 재마감 | 10만 건에서 늦게 보고된 사망이 3월 말 1건(174,360원), 6월 말 2건(40,820원)을 유지 계약에서 뺐다. 1차 마감본은 그대로 남긴다 | 늦게 온 해약과 가입은 고정 20건에서만 확인했다 |
| 오류 행 격리 | 규칙 12개로 거른다. 오류를 섞은 배치 두 개에서 33행과 8행을 사유와 함께 떼어 냈다 | 오류는 손으로 만들었다. 규칙이 거르지 못하는 경우도 있다([목록](docs/data-dictionary.md#격리-quarantinecsv)) |
| SQL Server 구현 | 적재·격리·마감을 T-SQL로 따로 작성했다. 데이터 8가지에서 결과 파일이 SQLite 결과와 바이트까지 같다([대조표](docs/performance.md#대조-결과)) | 양쪽에 똑같이 들어간 잘못은 이 대조로 찾지 못한다 |
| 해지율 변화 표본 | 같은 10만 건에서 2023년 7월~2025년 6월의 13~24회차(가입 뒤 13~24번째 보험료) 해지율만 올려 보았다. 납입기일이 이 기간에 든 13~24회차의 실효·해약이 3,102건에서 4,165건으로 늘어 우연과 구별된다 | 일부러 넣은 변화이고 실제 시장의 해지율이 변했다는 근거가 아니다. 두 표본은 계약과 난수가 같아 서로 독립이 아니다 |

사건 이력은 04번(경험통계)의 입력으로 쓰려고 만들었다. 03번(모델 입력)과 09번(마감 통제)에도 넘길 계획이다. 열의 뜻과 값마다의 근거는 [데이터 사전](docs/data-dictionary.md)에 있다.

## 실행

Python 3.10 이상만 있으면 된다. 별도 패키지나 데이터베이스 서버는 필요 없다. SQL Server 예제에만 Docker가 필요하다. 명령은 이 폴더에서 실행한다.

### 3건 예제

```bash
python3 run.py
```

```text
13 합성 계약 표본 | 평가일별 유지 계약과 월보험료
2025-03-31  2건 (A, B)  30,000원
2025-06-30  2건 (A, C)  40,000원
```

**유지 계약은 2건으로 같지만 월보험료 합계는 10,000원 늘었다.** 월 20,000원인 B가 6월 30일에 해지되고, 월 30,000원인 C가 4월 1일에 가입했기 때문이다. 가입일은 보장에 포함하고 해지일부터 제외한다.

### 두 분기 마감과 재마감

손으로 검산한 계약 20건으로, 늦게 들어온 사건이 마감 결과를 어떻게 바꾸는지 본다.

```bash
python3 close.py data/fixed20
```

첫 줄에는 결과를 쓴 폴더가 나오고, 이어서 마감 6건이 나온다. 마지막 두 줄은 다음과 같다.

```text
2025-06-30-initial     확정  원천     73  통과     73  격리    0  유지    11  납입 중    10        170,400원
2025-06-30-reclose     확정  원천     79  통과     79  격리    0  유지    10  납입 중     9        137,800원
```

**같은 6월 30일인데 재마감에서 월보험료가 32,600원 줄었다.** 7월 1일 1차 마감(`initial`)과 7월 3일 재마감(`reclose`) 사이에 사건 세 건이 들어왔다. 6월 30일 해약(−20,000원), 6월 27일 사망(−21,000원), 6월 25일 가입(+8,400원)이다. 계약별 차이는 [재마감 차이표](results/fixed20/reclose_diff.csv)에, 손계산은 [기대값 문서](docs/fixed20-expected.md)에 있다.

### 오류 행 격리

오류가 섞인 배치(한 번에 들어온 데이터 묶음)를 함께 적재하면 오류 행만 떼어 내고 마감을 `보류`로 표시한다.

```bash
python3 close.py data/fixed20 --with data/errors/B-ERR
python3 close.py data/fixed20 --with data/errors/B-HIST --out results/fixed20-with-history-errors
```

- `B-ERR`에는 중복 사건 번호, 가입 전 사건, 사망 뒤 사건 같은 오류가 있다. 6월 30일 재마감에서 원천 114행이 통과 81행과 [격리 33행](results/fixed20-with-errors/quarantine.csv)으로 나뉜다. 유지 계약과 보험료는 오류가 없을 때와 같다.
- `B-HIST`에는 한 행만 보면 멀쩡하지만 이력으로는 일어날 수 없는 사건이 있다. 해약 뒤의 사건, 실효(보험료 미납으로 효력을 잃음) 없는 부활 등 [8행](results/fixed20-with-history-errors/quarantine.csv)이 격리된다. 함께 넣은 정상 사건 4행은 통과하고, 그중 하나가 부활이라 유지 계약이 10건에서 11건으로 는다.

### SQL Server에서 같은 마감

같은 데이터를 두 엔진으로 각각 마감하고 결과 파일을 바이트로 비교한다.

```bash
python3 sqlserver.py up --accept-eula
python3 sqlserver.py verify data/fixed20
python3 sqlserver.py down
```

`verify`의 출력은 다음과 같다. 시간은 실행할 때마다 다르다. 한 파일이라도 다르면 처음 다른 줄을 보이고 종료 코드 1로 끝난다.

```text
SQL Server: 복사 0.2초, 적재 1.6초, 격리 1.1초, 마감 0.8초, 내보내기 3.1초
SQLite: 전체 0.0초
견준 파일 11개, 10,109바이트
fixed20: 두 엔진의 결과가 바이트까지 같다
```

- **사용권** — SQL Server 2022 Developer Edition을 쓴다. 무료지만 개발·시험에만 쓸 수 있다. `--accept-eula`를 붙이면 실행하는 사람이 [마이크로소프트 사용권에 동의](https://go.microsoft.com/fwlink/?linkid=857698)하는 것이다. 붙이지 않으면 안내만 나오고 끝난다.
- **설치와 정리** — 처음에는 이미지 약 2GB를 내려받는다. 컨테이너의 메모리 한도는 6GB이고 포트는 열지 않는다. 비밀번호는 무작위로 만들어 `var/`에만 둔다. `down`은 이 도구가 만든 컨테이너와 그 안의 데이터베이스, 비밀번호 파일만 지운다. 내려받은 이미지는 남는다.
- **직접 조회하기** — `python3 sqlserver.py close data/fixed20`은 결과를 `var/sqlserver/`에 쓴다. 데이터베이스는 `down`을 실행할 때까지 컨테이너에 남는다(고정 20건 약 84MB, 10만 건 한 벌 약 2.3GB). 같은 데이터로 `verify`를 실행하면 `close`가 남긴 데이터베이스를 지우고 새로 만든다.

T-SQL은 `sqlserver/` 폴더에 원천·정제·산출·보고 영역(스키마 `src`·`clean`·`calc`·`report`)으로 나누어 두었다. 마감 계산은 [04_close.sql](sqlserver/04_close.sql)에 있다.

### 10만 건 표본

원천이 한 벌에 약 880MB라서 저장소에는 해시와 마감 요약, 비교표만 있다. 원천은 다음 명령으로 만든다.

```bash
python3 generate.py --large
git diff --exit-code HEAD -- data/full100k.sha256 results/full100k-control results/full100k-shifted
python3 compare.py --large
```

- 첫 명령은 두 벌을 만들고 마감한다. 20~28분 걸렸고 메모리를 최대 3.2GB 썼다. 디스크는 도중에 최대 4.9GB, 끝난 뒤 `var/`에 2.9GB를 쓴다. 여유 공간은 10GB를 권한다.
- 둘째 명령은 다시 만든 결과가 저장소에 커밋된 것과 같은지 확인한다. 아무것도 나오지 않으면 같다.
- 셋째 명령은 1분쯤 걸리고 [10만 건 비교표](results/comparison-100k.md)를 다시 쓴다.

두 엔진의 대조는 `python3 sqlserver.py verify var/data/full100k-control`로 한다. 한 벌에 7분 남짓 걸렸고, 이것까지 하려면 여유 공간 20GB를 권한다. 단계별 시간은 [실행 시간 기록](docs/performance.md#걸린-시간)에 있다.

### 생성 데이터와 비교표

```bash
python3 generate.py
python3 compare.py
```

`generate.py`는 100건, 1,000건 두 벌, 회사 자산 500건을 고정 시드(난수의 시작값)로 다시 만들고 계약 데이터를 마감한다. 저장소에 있는 파일과 바이트까지 같은 결과가 나온다. `compare.py`는 생성 결과를 설정값과 비교하고 공개 통계를 나란히 보인다.

| 비교표 | 전체 행 | 통과 | 실패 | 판정하지 않음 | 95% 구간을 벗어난 행 |
|---|---:|---:|---:|---:|---:|
| 1,000건 [comparison.md](results/comparison.md) | 47 | 41 | 0 | 6 | 22행 중 4행 |
| 10만 건 [comparison-100k.md](results/comparison-100k.md) | 49 | 44 | 0 | 5 | 24행 중 2행 |

우연히 벗어날 것으로 기대되는 행은 표마다 약 1행이다. 1,000건은 이보다 많아 드물게 나오는 표본이다. 결과를 본 뒤 시드나 판정 기준을 바꾸지 않았다. 통과는 정한 규칙대로 만들어졌다는 뜻이며, 실제 정기보험과 같다는 증명이 아니다.

### 시험

```bash
python3 -m unittest discover -s tests
```

Docker가 없거나 서버가 꺼져 있으면 약 35초 걸리고, SQL Server가 필요한 시험은 이유를 알리며 건너뛴다. 서버를 켜 두면 모두 돌고 7~8분 걸린다.

고정 20건의 손계산 기대값, 오류 격리와 입력 누락, 생성 규칙, 문서의 숫자를 확인한다. 100건과 1,000건은 다시 만들어 저장소의 파일과 바이트까지 비교한다. 10만 건은 저장소에 있는 요약만 확인한다. 처음부터 다시 만들어 비교하는 시험은 명령 앞에 `ACTUARY_LARGE=1`을 붙일 때만 돌고 20~30분이 더 걸린다. 3건 예제만 보려면 `python3 -m unittest tests.test_snapshot`을 실행한다.

## 완료 기준

- [x] 두 분기 말의 잔존 계약과 보험료를 원천에서 재구성하고 오류 행을 분리한다.
  - **재현** `python3 close.py data/fixed20`, `python3 close.py data/fixed20 --with data/errors/B-ERR`, `python3 generate.py`, `python3 generate.py --large`, `python3 sqlserver.py verify data/fixed20`
  - **증빙** 고정 20건의 [손계산 기대값](docs/fixed20-expected.md)과 [마감 요약](results/fixed20/close_summary.csv), [격리 33행](results/fixed20-with-errors/quarantine.csv), 10만 건의 [마감 요약](results/full100k-control/close_summary.csv)·[증감 대사](results/full100k-control/rollforward.csv)·[재마감 차이](results/full100k-control/reclose_diff.csv), [두 엔진의 대조 결과](docs/performance.md#대조-결과)
  - **한계** 재마감으로 값이 바뀌는 사례는 고정 20건의 3건과 10만 건의 늦게 보고된 사망 3건이다. 100건과 1,000건에는 없다. 생성 데이터에는 오류를 넣지 않아 격리는 고정 20건에 붙인 배치 두 개에서만 확인했다. 모두 합성 데이터다.
- [x] 실행 근거와 미구현 범위를 개발 명세에 따라 남겼다.
  - **재현** `python3 compare.py`, `python3 -m unittest discover -s tests`
  - **증빙** [데이터 사전](docs/data-dictionary.md), 공개 통계 비교표([1,000건](results/comparison.md), [10만 건](results/comparison-100k.md)), [엔진 대조와 실행 시간](docs/performance.md), 설계 문서([첫 마감](docs/2026-12-23-synthetic-term-life-design.md), [10만 건과 SQL Server](docs/2026-12-24-large-sample-sqlserver-design.md))
  - **한계** 가입자 구성, 해지율, 부활률은 공개 통계가 부족해 가정이 많다. 데이터 사전에 값마다 근거를 구분해 적었다. 10만 건의 사망 173건으로는 전체와 남녀 수준까지만 볼 수 있고 나이별 사망률은 볼 수 없다.

이 체크는 [명세의 업무 범위](warehouse.md#업무-범위) 가운데 계약 마감이 끝났다는 뜻이다. 다음은 **아직 만들지 않았다.**

- 명세의 부하 시험(계약 10만·담보 25만·사고 5만·자산 2만 건). 10만 건 마감에 걸린 시간만 [기록](docs/performance.md)했다
- 요약 테이블·파티션의 적용 전후 비교
- 경과기간, 노출량(위험에 놓인 기간), A/E(실제/예상 비율)의 SQL 집계와 독립 계산의 비교
- 사업비 이력, 금리·가정·평가 결과를 실행 ID로 잇는 일
- 03번 모델 입력까지 이어지는 보험료 대사
- ERD(테이블 관계도)와 데이터 품질 검증 보고서
- 종신·건강보험 등 다른 상품과 손해보험

프로젝트 ID · `actuarial-data-warehouse`
