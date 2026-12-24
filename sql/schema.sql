-- 적재 스키마: staging(원문 그대로, 모두 TEXT) → 통과 테이블(형 변환) 또는 quarantine.
-- ID는 TEXT라 앞자리 0이 남는다. 결측은 staging에서 빈 문자열, 통과 테이블에서 NULL이다.

-- ---------------------------------------------------------------- staging
CREATE TABLE stg_contracts (
    stg_id INTEGER PRIMARY KEY,
    policy_id TEXT, product_id TEXT, group_id TEXT, issue_date TEXT, birth_date TEXT,
    entry_age TEXT, sex TEXT, term_months TEXT, pay_months TEXT, sum_insured_krw TEXT,
    risk_class TEXT, channel TEXT, payment_method TEXT, pricing_basis TEXT,
    monthly_premium_krw TEXT,
    as_of_date TEXT, source_system TEXT, load_batch_id TEXT, created_at TEXT, data_version TEXT
);

CREATE TABLE stg_coverages (
    stg_id INTEGER PRIMARY KEY,
    policy_id TEXT, coverage_id TEXT, sum_insured_krw TEXT, monthly_premium_krw TEXT,
    as_of_date TEXT, source_system TEXT, load_batch_id TEXT, created_at TEXT, data_version TEXT
);

CREATE TABLE stg_events (
    stg_id INTEGER PRIMARY KEY,
    event_id TEXT, policy_id TEXT, event_type TEXT, event_date TEXT, loaded_at TEXT, cause TEXT,
    as_of_date TEXT, source_system TEXT, load_batch_id TEXT, created_at TEXT, data_version TEXT
);

CREATE TABLE stg_transactions (
    stg_id INTEGER PRIMARY KEY,
    event_id TEXT, item TEXT, amount_krw TEXT,
    as_of_date TEXT, source_system TEXT, load_batch_id TEXT, created_at TEXT, data_version TEXT
);

-- ---------------------------------------------------------------- 통과분
CREATE TABLE contracts (
    policy_id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    issue_date TEXT NOT NULL,
    birth_date TEXT NOT NULL,
    entry_age INTEGER NOT NULL,
    sex TEXT NOT NULL CHECK (sex IN ('M', 'F')),
    term_months INTEGER NOT NULL,
    pay_months INTEGER NOT NULL,
    sum_insured_krw INTEGER NOT NULL,
    risk_class TEXT NOT NULL,
    channel TEXT NOT NULL,
    payment_method TEXT NOT NULL,
    pricing_basis TEXT NOT NULL,
    monthly_premium_krw INTEGER NOT NULL,
    as_of_date TEXT NOT NULL, source_system TEXT NOT NULL, load_batch_id TEXT NOT NULL,
    created_at TEXT NOT NULL, data_version TEXT NOT NULL
);

CREATE TABLE coverages (
    policy_id TEXT NOT NULL,
    coverage_id TEXT NOT NULL CHECK (coverage_id IN ('MAIN', 'ADB')),
    sum_insured_krw INTEGER NOT NULL,
    monthly_premium_krw INTEGER NOT NULL,
    as_of_date TEXT NOT NULL, source_system TEXT NOT NULL, load_batch_id TEXT NOT NULL,
    created_at TEXT NOT NULL, data_version TEXT NOT NULL,
    PRIMARY KEY (policy_id, coverage_id)
);

CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    policy_id TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN (
        'issue', 'premium', 'surrender', 'lapse', 'reinstatement', 'death', 'maturity', 'paid_up')),
    event_date TEXT NOT NULL,
    loaded_at TEXT NOT NULL,
    cause TEXT CHECK (cause IS NULL OR cause IN ('disease', 'accident')),
    as_of_date TEXT NOT NULL, source_system TEXT NOT NULL, load_batch_id TEXT NOT NULL,
    created_at TEXT NOT NULL, data_version TEXT NOT NULL
);
-- 사건 규칙이 행마다 그 계약의 사망·만기·해약·실효·부활을 찾는다(event_after_death,
-- premium_after_maturity, event_after_termination, reinstatement_without_lapse,
-- event_while_lapsed).
-- 이 색인이 없으면 적재가 사건 수의 제곱에 비례한다.
CREATE INDEX events_policy_type ON events (policy_id, event_type);

CREATE TABLE transactions (
    event_id TEXT NOT NULL,
    item TEXT NOT NULL CHECK (item IN (
        'premium', 'arrears_premium', 'death_benefit', 'adb_benefit', 'surrender_value')),
    amount_krw INTEGER NOT NULL,
    as_of_date TEXT NOT NULL, source_system TEXT NOT NULL, load_batch_id TEXT NOT NULL,
    created_at TEXT NOT NULL, data_version TEXT NOT NULL,
    PRIMARY KEY (event_id, item)
);

-- 같은 내용으로 다시 온 행: 통과로 세지만 통과 테이블에 두 번째 행을 넣지 않는다.
CREATE TABLE resends (
    source_table TEXT NOT NULL,
    row_key TEXT NOT NULL,
    load_batch_id TEXT NOT NULL,
    loaded_at TEXT NOT NULL
);

-- 마감 목록(통제 파일, 메타데이터 열 없음)
CREATE TABLE closes (
    close_id TEXT PRIMARY KEY,
    as_of_date TEXT NOT NULL,
    close_type TEXT NOT NULL CHECK (close_type IN ('initial', 'reclose')),
    cutoff_at TEXT NOT NULL,
    data_version TEXT NOT NULL,
    observation_start TEXT NOT NULL
);

-- ---------------------------------------------------------------- 격리
CREATE TABLE quarantine (
    quarantine_id INTEGER PRIMARY KEY,
    source_table TEXT NOT NULL,
    row_key TEXT NOT NULL,
    load_batch_id TEXT NOT NULL,
    loaded_at TEXT NOT NULL,
    rule TEXT NOT NULL,
    reason TEXT NOT NULL,
    raw_json TEXT NOT NULL
);
