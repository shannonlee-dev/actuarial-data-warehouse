# 13. 계리 데이터웨어하우스

[업무 범위](warehouse.md#업무-범위) · [첫 구현과 검증](warehouse.md)

보험사 리스크관리와 IFRS17 부채평가 직무를 준비하는 교육용 프로젝트다. **계약 원장에서 특정 평가일의 상태와 보험료를 재구성하고 마감 이후 정정 내역을 추적한다.**

- 이 폴더 안에서 개발한다. 다른 프로젝트 번호는 자료의 생산자나 소비자를 가리킨다. 외부 입력을 받기 전에는 명세의 합성 예제를 쓴다.
- 계산과 검증에 같은 결과 열을 재사용하지 않는다. 입력 오류와 검증 실패를 결과 0으로 숨기지 않는다.
- 중복 거래 키, 가입 전 사고, 사망 후 해지, 만기 후 보험료를 격리한다. 담보 두 개를 연결해도 계약 보험료가 두 번 집계되면 안 된다.
- Python 3.10 이상에서 `python3 run.py`와 `python3 -m unittest discover -s tests -v`로 표본을 확인한다.
- `python3 generate.py`, `python3 close.py data/fixed20`, `python3 close.py data/fixed20 --with data/errors/B-ERR`, `python3 compare.py`로 데이터와 마감 결과를 다시 만든다. 이력 오류는 `python3 close.py data/fixed20 --with data/errors/B-HIST --out results/fixed20-with-history-errors`로 마감한다.
- `python3 generate.py --large`, `python3 compare.py --large`로 10만 건 표본과 비교표를 다시 만든다. 원천은 저장소에 없는 `var/`에 쓴다.
- `python3 sqlserver.py up --accept-eula`, `python3 sqlserver.py verify data/fixed20`, `python3 sqlserver.py down`으로 SQL Server 결과를 SQLite와 대조한다. Docker와 사용권 동의가 필요하다.

완료 시 [완료 기준](warehouse.md#완료-기준)별로 재현 절차, 증빙 위치와 남은 한계를 표시한다. 개별 예제의 통과와 전체 업무의 완료를 구분한다.
