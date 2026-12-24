-- 원천(src) → 정제(clean). 산출(calc)과 보고(report)는 뒤의 스크립트가 만든다.
--
-- 데이터베이스는 Latin1_General_100_BIN2_UTF8로 만들어 글자를 UTF-8 바이트 순서로 비교한다.
-- 그래도 T-SQL의 =, <, IN, 색인은 끝의 빈칸을 무시한다('A' = 'A '). SQLite는 무시하지 않는다.
-- 그래서 원천의 글자를 견줄 때는 varbinary로 바꿔 바이트로 견주고, 그 뒤에는 번호(seq)로 잇는다.
CREATE SCHEMA src;
GO
CREATE SCHEMA clean;
GO

-- ---------------------------------------------------------------- 원천: CSV 원문, 모두 문자열
-- line_no  파일에 적힌 순서. 데이터셋, 추가 배치 순으로 이어서 센다.
-- seq      처리 순서. 규칙은 seq가 앞선 행만 보고 판단한다.
-- 값은 400바이트까지다. 더 길면 자르지 않고 적재를 멈춘다. 결측은 빈 문자열이다.
CREATE TABLE src.contracts (
    seq int NOT NULL PRIMARY KEY,
    line_no int NOT NULL,
    policy_id varchar(400) NOT NULL,
    product_id varchar(400) NOT NULL,
    group_id varchar(400) NOT NULL,
    issue_date varchar(400) NOT NULL,
    birth_date varchar(400) NOT NULL,
    entry_age varchar(400) NOT NULL,
    sex varchar(400) NOT NULL,
    term_months varchar(400) NOT NULL,
    pay_months varchar(400) NOT NULL,
    sum_insured_krw varchar(400) NOT NULL,
    risk_class varchar(400) NOT NULL,
    channel varchar(400) NOT NULL,
    payment_method varchar(400) NOT NULL,
    pricing_basis varchar(400) NOT NULL,
    monthly_premium_krw varchar(400) NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE src.coverages (
    seq int NOT NULL PRIMARY KEY,
    line_no int NOT NULL,
    policy_id varchar(400) NOT NULL,
    coverage_id varchar(400) NOT NULL,
    sum_insured_krw varchar(400) NOT NULL,
    monthly_premium_krw varchar(400) NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE src.events (
    seq int NOT NULL PRIMARY KEY,
    line_no int NOT NULL,
    event_id varchar(400) NOT NULL,
    policy_id varchar(400) NOT NULL,
    event_type varchar(400) NOT NULL,
    event_date varchar(400) NOT NULL,
    loaded_at varchar(400) NOT NULL,
    cause varchar(400) NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE src.transactions (
    seq int NOT NULL PRIMARY KEY,
    line_no int NOT NULL,
    event_id varchar(400) NOT NULL,
    item varchar(400) NOT NULL,
    amount_krw varchar(400) NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL
);

-- 마감 목록(통제 파일, 메타데이터 열 없음)
CREATE TABLE src.closes (
    seq int NOT NULL PRIMARY KEY,
    line_no int NOT NULL,
    close_id varchar(400) NOT NULL,
    as_of_date varchar(400) NOT NULL,
    close_type varchar(400) NOT NULL,
    cutoff_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL,
    observation_start varchar(400) NOT NULL
);

-- ---------------------------------------------------------------- 정제: 통과분
-- seq는 통과한 원천 행의 처리 순서이고 이 행의 번호로 쓴다. 업무 키(policy_id 등)를 고유
-- 색인으로 두지 않는 까닭은 색인이 'A'와 'A '를 같은 키로 보기 때문이다. 키가 하나뿐인지는
-- 03_quarantine.sql이 바이트로 확인한다.
CREATE TABLE clean.contracts (
    seq int NOT NULL PRIMARY KEY,
    policy_id varchar(400) NOT NULL,
    product_id varchar(400) NOT NULL,
    group_id varchar(400) NOT NULL,
    issue_date date NOT NULL,
    birth_date date NOT NULL,
    entry_age bigint NOT NULL,
    sex char(1) NOT NULL CHECK (sex IN ('M', 'F')),
    term_months bigint NOT NULL,
    pay_months bigint NOT NULL,
    sum_insured_krw bigint NOT NULL,
    risk_class varchar(400) NOT NULL,
    channel varchar(400) NOT NULL,
    payment_method varchar(400) NOT NULL,
    pricing_basis varchar(400) NOT NULL,
    monthly_premium_krw bigint NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(25) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE clean.coverages (
    seq int NOT NULL PRIMARY KEY,
    policy_id varchar(400) NOT NULL,
    coverage_id varchar(4) NOT NULL CHECK (coverage_id IN ('MAIN', 'ADB')),
    sum_insured_krw bigint NOT NULL,
    monthly_premium_krw bigint NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(25) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE clean.events (
    seq int NOT NULL PRIMARY KEY,
    contract_seq int NOT NULL REFERENCES clean.contracts (seq),
    event_id varchar(400) NOT NULL,
    policy_id varchar(400) NOT NULL,
    event_type varchar(13) NOT NULL CHECK (event_type IN (
        'issue', 'premium', 'surrender', 'lapse', 'reinstatement', 'death', 'maturity', 'paid_up')),
    event_date date NOT NULL,
    loaded_at varchar(25) NOT NULL,
    cause varchar(8) NULL CHECK (cause IN ('disease', 'accident')),
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(400) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE clean.transactions (
    seq int NOT NULL PRIMARY KEY,
    event_id varchar(400) NOT NULL,
    item varchar(15) NOT NULL CHECK (item IN (
        'premium', 'arrears_premium', 'death_benefit', 'adb_benefit', 'surrender_value')),
    amount_krw bigint NOT NULL,
    as_of_date varchar(400) NOT NULL,
    source_system varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    created_at varchar(25) NOT NULL,
    data_version varchar(400) NOT NULL
);

CREATE TABLE clean.closes (
    seq int NOT NULL PRIMARY KEY,
    close_id varchar(400) NOT NULL,
    as_of_date date NOT NULL,
    close_type varchar(7) NOT NULL CHECK (close_type IN ('initial', 'reclose')),
    cutoff_at varchar(25) NOT NULL,         -- 원문. 견줄 때는 clean.to_kst로 바꾼다
    data_version varchar(400) NOT NULL,
    observation_start date NOT NULL
);

-- 같은 내용으로 다시 온 행: 통과로 세지만 통과 테이블에 두 번째 행을 넣지 않는다.
CREATE TABLE clean.resends (
    resend_id int NOT NULL IDENTITY PRIMARY KEY,
    source_table varchar(12) NOT NULL,
    row_key varchar(801) NOT NULL,          -- 키 두 개를 |로 이은 길이
    load_batch_id varchar(400) NOT NULL,
    loaded_at varchar(400) NOT NULL
);

-- ---------------------------------------------------------------- 정제: 규칙과 격리
-- 규칙의 조건은 03_quarantine.sql에 있다. 한 행에 여러 규칙이 걸리면 rule_no가 가장 작은 것만 적는다.
CREATE TABLE clean.rules (
    rule_no int NOT NULL PRIMARY KEY,
    rule_name varchar(40) NOT NULL UNIQUE,
    source_table varchar(12) NOT NULL,
    reason varchar(200) NOT NULL
);

INSERT INTO clean.rules (rule_no, rule_name, source_table, reason) VALUES
    ( 1, 'missing_event_type',          'events',    '종료코드 결측'),
    ( 2, 'unknown_policy_id',           'events',    'ID 앞자리 0 누락 등 계약 없음'),
    ( 3, 'duplicate_event_id',          'events',    '중복 사건 키'),
    ( 4, 'loaded_before_event',         'events',    '보고일이 사건일보다 앞섬'),
    ( 5, 'event_before_issue',          'events',    '가입 전 사고'),
    ( 6, 'event_after_death',           'events',    '사망 후 사건'),
    ( 7, 'premium_after_maturity',      'events',    '만기 후 보험료'),
    ( 8, 'zero_sum_insured',            'contracts', '가입금액 0'),
    ( 9, 'conflicting_contract_resend', 'contracts', '속성이 바뀐 재적재'),
    (10, 'event_after_termination',     'events',    '해약·만기 후 사건'),
    (11, 'reinstatement_without_lapse', 'events',    '실효 없는 부활'),
    (12, 'event_while_lapsed',          'events',    '실효 중 사건');

CREATE TABLE clean.quarantine (
    quarantine_id int NOT NULL IDENTITY PRIMARY KEY,
    source_table varchar(12) NOT NULL,
    row_key varchar(400) NOT NULL,
    load_batch_id varchar(400) NOT NULL,
    loaded_at varchar(400) NOT NULL,
    rule_name varchar(40) NOT NULL REFERENCES clean.rules (rule_name),
    reason varchar(200) NOT NULL,
    raw_json varchar(max) NOT NULL
);
GO

-- ---------------------------------------------------------------- 값 읽기
-- 숫자(0-9)로만 된 글자를 정수로 바꾼다. 아니면 NULL이다. 앞의 0은 무시하고, bigint보다 큰 수는
-- SQLite의 CAST처럼 가장 큰 값이 된다.
CREATE FUNCTION clean.to_integer (@value varchar(400)) RETURNS bigint AS
BEGIN
    RETURN CASE WHEN DATALENGTH(@value) > 0 AND @value NOT LIKE '%[^0-9]%'
                THEN COALESCE(TRY_CAST(@value AS bigint), 9223372036854775807) END;
END;
GO

-- 달력에 있는 YYYY-MM-DD 날짜면 1
CREATE FUNCTION clean.is_date (@value varchar(400)) RETURNS bit AS
BEGIN
    RETURN CASE WHEN DATALENGTH(@value) = 10
                 AND @value LIKE '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                 AND TRY_CONVERT(date, @value, 23) IS NOT NULL THEN 1 ELSE 0 END;
END;
GO

-- YYYY-MM-DDThh:mm:ss+09:00 형식이면 1. 모두 이 형식이어야 글자 비교가 시각 비교다.
CREATE FUNCTION clean.is_timestamp (@value varchar(400)) RETURNS bit AS
BEGIN
    RETURN CASE WHEN DATALENGTH(@value) = 25
                 AND @value LIKE '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                               + 'T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]+09:00' THEN 1 ELSE 0 END;
END;
GO

-- JSON 글자. Python json.dumps(ensure_ascii=False)의 표기와 같다. STRING_ESCAPE는 /까지 \/로 바꾸므로
-- 그것만 되돌린다. 원문의 \는 이미 \\가 되어 있어 \/는 STRING_ESCAPE가 만든 것뿐이다.
-- UTF-8 varchar의 REPLACE는 이모지처럼 4바이트인 글자가 있으면 엉뚱한 자리를 바꾼다. nvarchar로 한다.
CREATE FUNCTION clean.json_text (@value varchar(400)) RETURNS varchar(max) AS
BEGIN
    RETURN CAST(CONCAT(N'"', REPLACE(CAST(STRING_ESCAPE(@value, 'json') AS nvarchar(max)),
                                     N'\/', N'/'), N'"') AS varchar(max));
END;
GO

-- YYYY-MM-DDThh:mm:ss+09:00 모양의 시각을 한국 시각의 같은 모양으로 바꾼다. 시간대는 +00:00처럼
-- 달라도 된다. 모양이 다르거나, 달력에 없거나, 한국 시각이 1~9999년을 벗어나면 NULL이다.
-- datetimeoffset은 ±14:00까지만 받으므로 쓰지 않는다.
CREATE FUNCTION clean.to_kst (@value varchar(400)) RETURNS varchar(25) AS
BEGIN
    IF DATALENGTH(@value) <> 25
       OR @value NOT LIKE '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                        + 'T[0-2][0-9]:[0-5][0-9]:[0-5][0-9][+-][0-2][0-9]:[0-5][0-9]'
       OR SUBSTRING(@value, 21, 2) > '23' OR RIGHT(@value, 6) = '-00:00'
        RETURN NULL;
    DECLARE @first datetime2(0) = '0001-01-01', @last datetime2(0) = '9999-12-31T23:59:00';
    DECLARE @local datetime2(0) = TRY_CONVERT(datetime2(0), LEFT(@value, 19), 126);
    DECLARE @offset int = (CAST(SUBSTRING(@value, 21, 2) AS int) * 60
                           + CAST(SUBSTRING(@value, 24, 2) AS int))
                          * CASE SUBSTRING(@value, 20, 1) WHEN '-' THEN -1 ELSE 1 END;
    DECLARE @utc_minute bigint = DATEDIFF_BIG(minute, @first, @local) - @offset;
    IF @local IS NULL OR @utc_minute < 0
       OR @utc_minute + 540 > DATEDIFF_BIG(minute, @first, @last)
        RETURN NULL;
    RETURN CONVERT(varchar(19), DATEADD(minute, 540 - @offset, @local), 126) + '+09:00';
END;
GO

-- 오류 문구에 쓰는 행의 키. 아주 긴 키가 문구의 한도를 다 써서 거절한 값이 잘리지 않게 줄인다.
CREATE FUNCTION clean.short_key (@key varchar(801)) RETURNS varchar(810) AS
BEGIN
    RETURN CONCAT(LEFT(@key, 200),
                  IIF(DATALENGTH(@key) > DATALENGTH(LEFT(@key, 200)), '…', ''));
END;
GO

-- 입력이 잘못되어 적재를 멈춘다. THROW는 문구의 %를 서식 기호로 읽으므로 두 번 적는다.
-- THROW의 문구는 2,048자까지라 원문은 앞 1,000자만 쓴다. 값은 400자, 줄인 키는 200자까지라 값이
-- 든 문구는 잘리지 않는다.
CREATE PROCEDURE clean.stop_load @message nvarchar(max) AS
BEGIN
    DECLARE @text nvarchar(2048) = REPLACE(LEFT(@message, 1000), N'%', N'%%');
    THROW 50001, @text, 1;
END;
GO
