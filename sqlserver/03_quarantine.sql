-- src의 행을 규칙으로 나눠 clean의 통과 테이블과 격리 목록에 넣는다.
--
-- 계약 → 담보 → 사건 → 거래 순서다. 규칙을 먼저 대 보고, 어느 규칙에도 걸리지 않은 행만 값을
-- 검사한다. 규칙이 모르는 잘못된 값이 통과분에 있으면 격리하지 않고 적재를 멈춘다.
--
-- 규칙은 "그때까지 통과한 행"과 견준다. 그래서 한 행을 격리하면 뒤 행의 판정이 바뀔 수 있다.
-- 행을 하나씩 도는 대신 다음과 같이 집합으로 처리한다(아래 "사건" 부분).
--   (1) 모두 통과했다고 치고 규칙을 한 번에 대 본다.
--   (2) 위반이 하나라도 있는 묶음만 처리 순서대로 한 순번씩 다시 확정한다. 묶음은 계약 번호나
--       사건 번호로 이어진 행 전체다.
-- 위반이 없는 묶음은 첫 행부터 차례로 보아도 모두 통과하므로 (1)로 끝난다. (2)에서는 앞 순번이
-- 모두 확정된 뒤에 다음 순번을 보고, 묶음이 다르면 서로 영향을 주지 않는다. 그래서 두 단계의
-- 결과는 행을 하나씩 처리한 것과 같다.
--
-- 한계: (2)는 가장 큰 묶음의 행 수만큼 되풀이한다. 5만 행이 이어진 묶음에 약 20초가 걸렸다. 계약
-- 수만 건이 같은 사건 번호를 쓰는 파일이 그렇다. 결과는 맞지만 느리므로, 묶음이
-- large_group(sqlcmd 변수)행보다 크면 경고를 낸다.
SET NOCOUNT ON;
SET XACT_ABORT ON;
GO

-- ================================================================ 계약
-- 숫자 열을 정수로 읽은 계약. 숫자가 아니면 NULL이다.
CREATE VIEW clean.contract_values AS
SELECT seq, line_no, policy_id, product_id, group_id, issue_date, birth_date,
       clean.to_integer(entry_age) AS entry_age, sex,
       clean.to_integer(term_months) AS term_months, clean.to_integer(pay_months) AS pay_months,
       clean.to_integer(sum_insured_krw) AS sum_insured_krw, risk_class, channel, payment_method,
       pricing_basis, clean.to_integer(monthly_premium_krw) AS monthly_premium_krw,
       as_of_date, source_system, load_batch_id, created_at, data_version
FROM src.contracts;
GO

-- 가입금액이 0이 아닌 행 가운데 계약 번호마다 첫 행이 통과한다(first_seq). 뒤에 온 행은 내용이
-- 같으면 재전송, 다르면 격리다.
SELECT seq, sum_insured_krw,
       MIN(CASE WHEN sum_insured_krw = 0 THEN NULL ELSE seq END)
           OVER (PARTITION BY CAST(policy_id AS varbinary(400))) AS first_seq
INTO #contract
FROM clean.contract_values;
-- 아래의 TOP (1) 검사는 첫 행만 찾으면 되어 두 표를 한 행씩 잇는 계획이 뽑히기도 한다. 작업표에
-- 색인이 없으면 그때마다 표를 처음부터 읽어 시간이 행 수의 제곱으로 늘어난다. 작업표마다 색인을 둔다.
CREATE UNIQUE CLUSTERED INDEX contract_seq ON #contract (seq);

SELECT w.seq, w.first_seq,
       CASE WHEN w.sum_insured_krw = 0 THEN 'zero_sum_insured'
            WHEN w.seq <> w.first_seq AND NOT EXISTS (      -- 키가 아닌 업무 열이 모두 같은가
                SELECT CAST(v.product_id AS varbinary(400)), CAST(v.group_id AS varbinary(400)),
                       CAST(v.issue_date AS varbinary(400)), CAST(v.birth_date AS varbinary(400)),
                       v.entry_age, CAST(v.sex AS varbinary(400)), v.term_months, v.pay_months,
                       v.sum_insured_krw, CAST(v.risk_class AS varbinary(400)),
                       CAST(v.channel AS varbinary(400)), CAST(v.payment_method AS varbinary(400)),
                       CAST(v.pricing_basis AS varbinary(400)), v.monthly_premium_krw
                INTERSECT
                SELECT CAST(f.product_id AS varbinary(400)), CAST(f.group_id AS varbinary(400)),
                       CAST(f.issue_date AS varbinary(400)), CAST(f.birth_date AS varbinary(400)),
                       f.entry_age, CAST(f.sex AS varbinary(400)), f.term_months, f.pay_months,
                       f.sum_insured_krw, CAST(f.risk_class AS varbinary(400)),
                       CAST(f.channel AS varbinary(400)), CAST(f.payment_method AS varbinary(400)),
                       CAST(f.pricing_basis AS varbinary(400)), f.monthly_premium_krw)
                THEN 'conflicting_contract_resend' END AS rule_name
INTO #contract_result
FROM #contract AS w
JOIN clean.contract_values AS v ON v.seq = w.seq
LEFT JOIN clean.contract_values AS f ON f.seq = w.first_seq;
CREATE UNIQUE CLUSTERED INDEX contract_result_seq ON #contract_result (seq);

-- 격리하지 않은 행(재전송 포함)의 값 검사
DECLARE @bad nvarchar(2048);
SELECT TOP (1) @bad = CONCAT('contracts ', clean.short_key(v.policy_id),
                             ': ', c.name, '의 값 ''', c.value, '''은 비어 있거나 허용하지 않는 값이다')
FROM #contract_result AS r
JOIN src.contracts AS v ON v.seq = r.seq
CROSS APPLY (VALUES
    ('policy_id', v.policy_id, IIF(TRIM(v.policy_id) <> '', 1, 0)),
    ('product_id', v.product_id, IIF(DATALENGTH(v.product_id) > 0, 1, 0)),
    ('group_id', v.group_id, IIF(DATALENGTH(v.group_id) > 0, 1, 0)),
    ('issue_date', v.issue_date, clean.is_date(v.issue_date)),
    ('birth_date', v.birth_date, clean.is_date(v.birth_date)),
    ('entry_age', v.entry_age, IIF(clean.to_integer(v.entry_age) >= 0, 1, 0)),
    ('sex', v.sex, IIF(v.sex IN ('M', 'F') AND DATALENGTH(v.sex) = 1, 1, 0)),
    ('term_months', v.term_months, IIF(clean.to_integer(v.term_months) >= 0, 1, 0)),
    ('pay_months', v.pay_months, IIF(clean.to_integer(v.pay_months) >= 0, 1, 0)),
    ('sum_insured_krw', v.sum_insured_krw, IIF(clean.to_integer(v.sum_insured_krw) >= 0, 1, 0)),
    ('risk_class', v.risk_class, IIF(DATALENGTH(v.risk_class) > 0, 1, 0)),
    ('channel', v.channel, IIF(DATALENGTH(v.channel) > 0, 1, 0)),
    ('payment_method', v.payment_method, IIF(DATALENGTH(v.payment_method) > 0, 1, 0)),
    ('pricing_basis', v.pricing_basis, IIF(DATALENGTH(v.pricing_basis) > 0, 1, 0)),
    ('monthly_premium_krw', v.monthly_premium_krw,
        IIF(clean.to_integer(v.monthly_premium_krw) >= 0, 1, 0)),
    ('as_of_date', v.as_of_date, IIF(DATALENGTH(v.as_of_date) > 0, 1, 0)),
    ('source_system', v.source_system, IIF(DATALENGTH(v.source_system) > 0, 1, 0)),
    ('load_batch_id', v.load_batch_id, IIF(DATALENGTH(v.load_batch_id) > 0, 1, 0)),
    -- 시각 형식은 통과 테이블에 들어갈 행만 본다. 재전송은 비어 있지만 않으면 된다
    ('created_at', v.created_at, IIF(clean.is_timestamp(v.created_at) = 1
                                     OR (r.seq <> r.first_seq AND DATALENGTH(v.created_at) > 0),
                                     1, 0)),
    ('data_version', v.data_version, IIF(DATALENGTH(v.data_version) > 0, 1, 0))
) AS c (name, value, is_ok)
WHERE r.rule_name IS NULL AND c.is_ok = 0
ORDER BY r.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

INSERT INTO clean.contracts WITH (TABLOCK)
    (seq, policy_id, product_id, group_id, issue_date, birth_date, entry_age, sex, term_months,
     pay_months, sum_insured_krw, risk_class, channel, payment_method, pricing_basis,
     monthly_premium_krw, as_of_date, source_system, load_batch_id, created_at, data_version)
SELECT v.seq, v.policy_id, v.product_id, v.group_id, v.issue_date,
       v.birth_date, v.entry_age, v.sex, v.term_months, v.pay_months,
       v.sum_insured_krw, v.risk_class, v.channel, v.payment_method, v.pricing_basis,
       v.monthly_premium_krw, v.as_of_date, v.source_system, v.load_batch_id, v.created_at,
       v.data_version
FROM #contract_result AS r
JOIN clean.contract_values AS v ON v.seq = r.seq
WHERE r.rule_name IS NULL AND r.seq = r.first_seq;

INSERT INTO clean.resends (source_table, row_key, load_batch_id, loaded_at)
SELECT 'contracts', v.policy_id, v.load_batch_id, v.created_at
FROM #contract_result AS r
JOIN src.contracts AS v ON v.seq = r.seq
WHERE r.rule_name IS NULL AND r.seq <> r.first_seq
ORDER BY r.seq;

INSERT INTO clean.quarantine
    (source_table, row_key, load_batch_id, loaded_at, rule_name, reason, raw_json)
SELECT 'contracts',
       CASE WHEN DATALENGTH(v.policy_id) > 0 THEN v.policy_id
            ELSE CONCAT('stg_id=', v.line_no) END,
       v.load_batch_id, v.created_at, u.rule_name, u.reason, j.raw_json
FROM #contract_result AS r
JOIN src.contracts AS v ON v.seq = r.seq
JOIN clean.rules AS u ON u.rule_name = r.rule_name
CROSS APPLY (
    SELECT CONCAT('{', STRING_AGG(CONCAT('"', c.name, '": ', clean.json_text(c.value)), ', ')
                           WITHIN GROUP (ORDER BY c.no), '}')
    FROM (VALUES
        (1, 'policy_id', v.policy_id), (2, 'product_id', v.product_id),
        (3, 'group_id', v.group_id), (4, 'issue_date', v.issue_date),
        (5, 'birth_date', v.birth_date), (6, 'entry_age', v.entry_age), (7, 'sex', v.sex),
        (8, 'term_months', v.term_months), (9, 'pay_months', v.pay_months),
        (10, 'sum_insured_krw', v.sum_insured_krw), (11, 'risk_class', v.risk_class),
        (12, 'channel', v.channel), (13, 'payment_method', v.payment_method),
        (14, 'pricing_basis', v.pricing_basis),
        (15, 'monthly_premium_krw', v.monthly_premium_krw), (16, 'as_of_date', v.as_of_date),
        (17, 'source_system', v.source_system), (18, 'load_batch_id', v.load_batch_id),
        (19, 'created_at', v.created_at), (20, 'data_version', v.data_version)
    ) AS c (no, name, value)
) AS j (raw_json)
ORDER BY r.seq;
GO

-- ================================================================ 담보
-- 담보에는 규칙이 없다. 같은 키로 다시 온 행은 내용이 같으면 재전송이고, 다르면 멈춘다.
SELECT seq, MIN(seq) OVER (PARTITION BY CAST(policy_id AS varbinary(400)),
                                        CAST(coverage_id AS varbinary(400))) AS first_seq
INTO #coverage
FROM src.coverages;
CREATE UNIQUE CLUSTERED INDEX coverage_seq ON #coverage (seq);

DECLARE @bad nvarchar(2048);
SELECT TOP (1) @bad = CONCAT('coverages ', clean.short_key(CONCAT(v.policy_id, '|', v.coverage_id)),
                             ': ', c.name, '의 값 ''', c.value, '''은 비어 있거나 허용하지 않는 값이다')
FROM #coverage AS r
JOIN src.coverages AS v ON v.seq = r.seq
CROSS APPLY (VALUES
    ('policy_id', v.policy_id, IIF(TRIM(v.policy_id) <> '', 1, 0)),
    ('coverage_id', v.coverage_id,
        IIF(v.coverage_id IN ('MAIN', 'ADB')
            AND DATALENGTH(v.coverage_id) = DATALENGTH(RTRIM(v.coverage_id)), 1, 0)),
    ('sum_insured_krw', v.sum_insured_krw, IIF(clean.to_integer(v.sum_insured_krw) >= 0, 1, 0)),
    ('monthly_premium_krw', v.monthly_premium_krw,
        IIF(clean.to_integer(v.monthly_premium_krw) >= 0, 1, 0)),
    ('as_of_date', v.as_of_date, IIF(DATALENGTH(v.as_of_date) > 0, 1, 0)),
    ('source_system', v.source_system, IIF(DATALENGTH(v.source_system) > 0, 1, 0)),
    ('load_batch_id', v.load_batch_id, IIF(DATALENGTH(v.load_batch_id) > 0, 1, 0)),
    ('created_at', v.created_at, IIF(clean.is_timestamp(v.created_at) = 1
                                     OR (r.seq <> r.first_seq AND DATALENGTH(v.created_at) > 0),
                                     1, 0)),
    ('data_version', v.data_version, IIF(DATALENGTH(v.data_version) > 0, 1, 0))
) AS c (name, value, is_ok)
WHERE c.is_ok = 0
ORDER BY r.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

SELECT TOP (1) @bad = CONCAT('coverages ', v.policy_id, '|', v.coverage_id,
                             ': 같은 키로 내용이 다른 행이 왔는데 이를 거르는 규칙이 없다')
FROM #coverage AS r
JOIN src.coverages AS v ON v.seq = r.seq
JOIN src.coverages AS f ON f.seq = r.first_seq
WHERE r.seq <> r.first_seq
  AND (clean.to_integer(v.sum_insured_krw) <> clean.to_integer(f.sum_insured_krw)
       OR clean.to_integer(v.monthly_premium_krw) <> clean.to_integer(f.monthly_premium_krw))
ORDER BY r.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

INSERT INTO clean.coverages WITH (TABLOCK)
    (seq, policy_id, coverage_id, sum_insured_krw, monthly_premium_krw, as_of_date, source_system,
     load_batch_id, created_at, data_version)
SELECT v.seq, v.policy_id, v.coverage_id, clean.to_integer(v.sum_insured_krw),
       clean.to_integer(v.monthly_premium_krw), v.as_of_date, v.source_system, v.load_batch_id,
       v.created_at, v.data_version
FROM #coverage AS r
JOIN src.coverages AS v ON v.seq = r.seq
WHERE r.seq = r.first_seq;

INSERT INTO clean.resends (source_table, row_key, load_batch_id, loaded_at)
SELECT 'coverages', CONCAT(v.policy_id, '|', v.coverage_id), v.load_batch_id, v.created_at
FROM #coverage AS r
JOIN src.coverages AS v ON v.seq = r.seq
WHERE r.seq <> r.first_seq
ORDER BY r.seq;
GO

-- ================================================================ 사건
-- 규칙이 보는 값만 모은 작업표. 계약과 사건은 번호로 가리킨다.
--   contract_seq  통과한 계약의 seq. 없는 계약이면 NULL
--   event_no      같은 사건 번호(event_id)를 쓰는 행 가운데 첫 행의 seq. 빈 번호는 통과하면
--                 적재가 멈추므로 잇지 않는다
--   event_type    '' 결측, '?' 허용하지 않는 값
--   passed        지금까지 통과한 행(또는 통과했다고 치는 행)
CREATE TABLE clean.event_work (
    seq int NOT NULL PRIMARY KEY,
    contract_seq int NULL,
    event_no int NOT NULL,
    event_type varchar(13) NOT NULL,
    event_date varbinary(400) NOT NULL,
    loaded_date varbinary(40) NOT NULL,         -- 적재 시각의 앞 10글자
    issue_date varbinary(10) NULL,
    passed bit NOT NULL,
    group_order int NULL,                       -- 묶음 안의 순번. 묶음 처리를 한 행만 있다
    rule_name varchar(40) NULL
);
GO

INSERT INTO clean.event_work WITH (TABLOCK)
    (seq, contract_seq, event_no, event_type, event_date, loaded_date, issue_date, passed)
SELECT e.seq, c.seq,
       CASE WHEN TRIM(e.event_id) = '' THEN e.seq
            ELSE MIN(e.seq) OVER (PARTITION BY CAST(e.event_id AS varbinary(400))) END,
       t.event_type, CAST(e.event_date AS varbinary(400)),
       CAST(SUBSTRING(e.loaded_at, 1, 10) AS varbinary(40)),
       CAST(CONVERT(varchar(10), c.issue_date, 23) AS varbinary(10)),
       -- 종류가 비었거나 계약이 없는 행은 다른 사건이 어떻든 격리된다. 처음부터 빼 둔다
       CASE WHEN t.event_type = '' OR c.seq IS NULL THEN 0 ELSE 1 END
FROM src.events AS e
LEFT JOIN clean.contracts AS c
    ON CAST(c.policy_id AS varbinary(400)) = CAST(e.policy_id AS varbinary(400))
CROSS APPLY (SELECT CASE
    WHEN TRIM(e.event_type) = '' THEN ''
    WHEN e.event_type IN ('issue', 'premium', 'surrender', 'lapse', 'reinstatement', 'death',
                          'maturity', 'paid_up')
         AND DATALENGTH(e.event_type) = DATALENGTH(RTRIM(e.event_type)) THEN e.event_type
    ELSE '?' END) AS t (event_type);

CREATE INDEX event_work_no ON clean.event_work (event_no) INCLUDE (passed);
-- 규칙은 계약의 상태를 바꾸는 사건만 찾는다. 대부분인 보험료 사건은 색인에 넣지 않는다
CREATE INDEX event_work_state ON clean.event_work (contract_seq, event_type, event_date)
    INCLUDE (passed)
    WHERE event_type IN ('surrender', 'lapse', 'reinstatement', 'death', 'maturity');
GO

-- 사건마다 처음 걸리는 규칙. passed = 1이고 먼저 온(seq가 앞선) 사건과 견준다.
-- (1)과 (2)가 이 뷰를 함께 쓰고, 달라지는 것은 passed뿐이다.
-- 색인을 정해 준다. 맡겨 두면 한 계약이나 사건 번호에 행이 몰렸을 때 그 행끼리 모두 견주는
-- 계획을 골라 시간이 행 수의 제곱으로 늘어난다.
CREATE VIEW clean.event_first_rule AS
SELECT w.seq, w.group_order, CASE
    WHEN w.event_type = '' THEN 'missing_event_type'
    WHEN w.contract_seq IS NULL THEN 'unknown_policy_id'
    WHEN EXISTS (SELECT 1 FROM clean.event_work AS p WITH (FORCESEEK, INDEX (event_work_no))
                 WHERE p.event_no = w.event_no AND p.passed = 1 AND p.seq < w.seq)
        THEN 'duplicate_event_id'
    WHEN w.loaded_date < w.event_date THEN 'loaded_before_event'
    WHEN w.event_date < w.issue_date THEN 'event_before_issue'
    WHEN EXISTS (SELECT 1 FROM clean.event_work AS p WITH (FORCESEEK, INDEX (event_work_state))
                 WHERE p.contract_seq = w.contract_seq AND p.passed = 1 AND p.seq < w.seq
                   AND p.event_type = 'death' AND p.event_date < w.event_date)
        THEN 'event_after_death'
    WHEN w.event_type = 'premium'
         AND EXISTS (SELECT 1 FROM clean.event_work AS p WITH (FORCESEEK, INDEX (event_work_state))
                     WHERE p.contract_seq = w.contract_seq AND p.passed = 1 AND p.seq < w.seq
                       AND p.event_type = 'maturity' AND p.event_date < w.event_date)
        THEN 'premium_after_maturity'
    WHEN EXISTS (SELECT 1 FROM clean.event_work AS p WITH (FORCESEEK, INDEX (event_work_state))
                 WHERE p.contract_seq = w.contract_seq AND p.passed = 1 AND p.seq < w.seq
                   AND p.event_type IN ('surrender', 'maturity') AND p.event_date < w.event_date)
        THEN 'event_after_termination'
    WHEN w.event_type = 'reinstatement' AND COALESCE(s.event_type, '') <> 'lapse'
        THEN 'reinstatement_without_lapse'
    -- 납입기일이 끝난 뒤 부활하면 같은 날 납입완료가 부활보다 먼저 온다. 그래서 납입완료는 뺀다
    WHEN w.event_type NOT IN ('reinstatement', 'paid_up') AND s.event_type = 'lapse'
        THEN 'event_while_lapsed'
    END AS rule_name
FROM clean.event_work AS w
-- 이 사건의 날짜 전 마지막 실효·부활. 같은 날이면 마감과 같은 순서(부활 다음 실효)로 본다
OUTER APPLY (SELECT TOP (1) p.event_type
             FROM clean.event_work AS p WITH (FORCESEEK, INDEX (event_work_state))
             WHERE p.contract_seq = w.contract_seq AND p.passed = 1 AND p.seq < w.seq
               AND p.event_type IN ('lapse', 'reinstatement') AND p.event_date < w.event_date
             ORDER BY p.event_date DESC, CASE p.event_type WHEN 'lapse' THEN 0 ELSE 1 END) AS s;
GO

-- (1) 모두 통과했다고 치고 규칙을 대 본다.
SELECT seq, rule_name
INTO #violation
FROM clean.event_first_rule
WHERE rule_name IS NOT NULL;

UPDATE w SET rule_name = v.rule_name
FROM clean.event_work AS w JOIN #violation AS v ON v.seq = w.seq
WHERE w.passed = 0;

-- (2) 위반이 있는 묶음을 처리 순서대로 한 순번씩 확정한다.
-- (2가) 서로 다른 계약이 함께 쓰는 사건 번호
SELECT DISTINCT w.event_no, w.contract_seq
INTO #link
FROM clean.event_work AS w
JOIN (SELECT event_no FROM clean.event_work WHERE passed = 1
      GROUP BY event_no HAVING MIN(contract_seq) < MAX(contract_seq)) AS d
    ON d.event_no = w.event_no
WHERE w.passed = 1;

-- (2나) 위반이 있거나 다른 계약과 이어진 계약. 처음에는 계약마다 한 묶음이고, 사건 번호로 이어진
-- 계약끼리 가장 작은 번호로 맞추기를 더 바뀌지 않을 때까지 되풀이한다.
SELECT DISTINCT w.contract_seq
INTO #violated
FROM clean.event_work AS w JOIN #violation AS v ON v.seq = w.seq
WHERE w.passed = 1;

SELECT contract_seq, contract_seq AS group_no
INTO #member
FROM (SELECT contract_seq FROM #violated UNION SELECT contract_seq FROM #link) AS m;

DECLARE @changed int = 1;
WHILE @changed > 0
BEGIN
    UPDATE m SET group_no = n.group_no
    FROM #member AS m
    JOIN (SELECT l.contract_seq, MIN(e.group_no) AS group_no
          FROM #link AS l
          JOIN (SELECT k.event_no, MIN(g.group_no) AS group_no
                FROM #link AS k JOIN #member AS g ON g.contract_seq = k.contract_seq
                GROUP BY k.event_no) AS e ON e.event_no = l.event_no
          GROUP BY l.contract_seq) AS n ON n.contract_seq = m.contract_seq
    WHERE n.group_no < m.group_no;
    SET @changed = @@ROWCOUNT;
END;

-- (2다) 위반이 있는 묶음의 행을 아직 정하지 않은 상태로 되돌리고 묶음 안의 순번을 매긴다.
WITH undecided AS (
    SELECT w.passed, w.group_order,
           ROW_NUMBER() OVER (PARTITION BY m.group_no ORDER BY w.seq) AS new_group_order
    FROM clean.event_work AS w
    JOIN #member AS m ON m.contract_seq = w.contract_seq
    WHERE w.passed = 1
      AND m.group_no IN (SELECT g.group_no FROM #member AS g
                         JOIN #violated AS d ON d.contract_seq = g.contract_seq)
)
UPDATE undecided SET passed = 0, group_order = new_group_order;

CREATE INDEX event_work_order ON clean.event_work (group_order) WHERE group_order IS NOT NULL;

-- sqlcmd는 배치가 끝나야 문구를 보인다. 경고가 되풀이보다 먼저 보이도록 GO로 나눈다.
DECLARE @largest int = (SELECT MAX(group_order) FROM clean.event_work
                        WHERE group_order IS NOT NULL);
IF @largest > $(large_group)
    PRINT CONCAT(N'경고: 사건 번호로 이어진 가장 큰 묶음이 ', @largest,
                 N'행이다. 한 행씩 확정하므로 오래 걸린다');
GO

-- (2라) 모든 묶음의 n번째 행을 한 번에 확정한다. 앞 순번은 이미 정해져 있다.
DECLARE @order int = 1, @last int = (SELECT MAX(group_order) FROM clean.event_work
                                     WHERE group_order IS NOT NULL);
-- 순번마다 커밋하면 그때마다 로그를 디스크에 쓰느라 훨씬 느리다. 한 트랜잭션으로 묶는다.
BEGIN TRANSACTION;
WHILE @order <= @last
BEGIN
    UPDATE w SET rule_name = r.rule_name, passed = IIF(r.rule_name IS NULL, 1, 0)
    FROM clean.event_work AS w
    JOIN clean.event_first_rule AS r ON r.seq = w.seq
    WHERE w.group_order = @order AND r.group_order = @order;
    SET @order += 1;
END;
COMMIT;

-- (3) 통과한 행의 값 검사. 규칙에 걸린 행은 값이 잘못되었어도 격리로 끝난다.
DECLARE @bad nvarchar(2048);
SELECT TOP (1) @bad = CONCAT('events ', clean.short_key(e.event_id),
                             ': ', c.name, '의 값 ''', c.value, '''은 비어 있거나 허용하지 않는 값이다')
FROM clean.event_work AS w
JOIN src.events AS e ON e.seq = w.seq
CROSS APPLY (VALUES
    ('event_id', e.event_id, IIF(TRIM(e.event_id) <> '', 1, 0)),
    ('event_type', e.event_type, IIF(w.event_type = '?', 0, 1)),
    ('event_date', e.event_date, clean.is_date(e.event_date)),
    ('loaded_at', e.loaded_at, clean.is_timestamp(e.loaded_at)),
    ('cause', e.cause, IIF(DATALENGTH(e.cause) = 0
                           OR (e.cause IN ('disease', 'accident')
                               AND DATALENGTH(e.cause) = DATALENGTH(RTRIM(e.cause))), 1, 0)),
    ('as_of_date', e.as_of_date, IIF(DATALENGTH(e.as_of_date) > 0, 1, 0)),
    ('source_system', e.source_system, IIF(DATALENGTH(e.source_system) > 0, 1, 0)),
    ('load_batch_id', e.load_batch_id, IIF(DATALENGTH(e.load_batch_id) > 0, 1, 0)),
    ('created_at', e.created_at, IIF(DATALENGTH(e.created_at) > 0, 1, 0)),
    ('data_version', e.data_version, IIF(DATALENGTH(e.data_version) > 0, 1, 0))
) AS c (name, value, is_ok)
WHERE w.passed = 1 AND c.is_ok = 0
ORDER BY w.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

INSERT INTO clean.events WITH (TABLOCK)
    (seq, contract_seq, event_id, policy_id, event_type, event_date, loaded_at, cause, as_of_date,
     source_system, load_batch_id, created_at, data_version)
SELECT e.seq, w.contract_seq, e.event_id, e.policy_id, e.event_type,
       e.event_date, e.loaded_at, CASE WHEN DATALENGTH(e.cause) > 0 THEN e.cause END,
       e.as_of_date, e.source_system, e.load_batch_id, e.created_at, e.data_version
FROM clean.event_work AS w
JOIN src.events AS e ON e.seq = w.seq
WHERE w.passed = 1;

INSERT INTO clean.quarantine
    (source_table, row_key, load_batch_id, loaded_at, rule_name, reason, raw_json)
SELECT 'events',
       CASE WHEN DATALENGTH(e.event_id) > 0 THEN e.event_id
            ELSE CONCAT('stg_id=', e.line_no) END,
       e.load_batch_id, e.loaded_at, u.rule_name, u.reason, j.raw_json
FROM clean.event_work AS w
JOIN src.events AS e ON e.seq = w.seq
JOIN clean.rules AS u ON u.rule_name = w.rule_name
CROSS APPLY (
    SELECT CONCAT('{', STRING_AGG(CONCAT('"', c.name, '": ', clean.json_text(c.value)), ', ')
                           WITHIN GROUP (ORDER BY c.no), '}')
    FROM (VALUES
        (1, 'event_id', e.event_id), (2, 'policy_id', e.policy_id),
        (3, 'event_type', e.event_type), (4, 'event_date', e.event_date),
        (5, 'loaded_at', e.loaded_at), (6, 'cause', e.cause), (7, 'as_of_date', e.as_of_date),
        (8, 'source_system', e.source_system), (9, 'load_batch_id', e.load_batch_id),
        (10, 'created_at', e.created_at), (11, 'data_version', e.data_version)
    ) AS c (no, name, value)
) AS j (raw_json)
ORDER BY e.seq;

DROP VIEW clean.event_first_rule;
DROP TABLE clean.event_work;
GO

-- ================================================================ 거래
SELECT seq, MIN(seq) OVER (PARTITION BY CAST(event_id AS varbinary(400)),
                                        CAST(item AS varbinary(400))) AS first_seq
INTO #transaction
FROM src.transactions;
CREATE UNIQUE CLUSTERED INDEX transaction_seq ON #transaction (seq);

DECLARE @bad nvarchar(2048);
SELECT TOP (1) @bad = CONCAT('transactions ', clean.short_key(CONCAT(v.event_id, '|', v.item)),
                             ': ', c.name, '의 값 ''', c.value, '''은 비어 있거나 허용하지 않는 값이다')
FROM #transaction AS r
JOIN src.transactions AS v ON v.seq = r.seq
CROSS APPLY (VALUES
    ('event_id', v.event_id, IIF(TRIM(v.event_id) <> '', 1, 0)),
    ('item', v.item, IIF(v.item IN ('premium', 'arrears_premium', 'death_benefit', 'adb_benefit',
                                    'surrender_value')
                         AND DATALENGTH(v.item) = DATALENGTH(RTRIM(v.item)), 1, 0)),
    ('amount_krw', v.amount_krw, IIF(clean.to_integer(v.amount_krw) >= 0, 1, 0)),
    ('as_of_date', v.as_of_date, IIF(DATALENGTH(v.as_of_date) > 0, 1, 0)),
    ('source_system', v.source_system, IIF(DATALENGTH(v.source_system) > 0, 1, 0)),
    ('load_batch_id', v.load_batch_id, IIF(DATALENGTH(v.load_batch_id) > 0, 1, 0)),
    ('created_at', v.created_at, IIF(clean.is_timestamp(v.created_at) = 1
                                     OR (r.seq <> r.first_seq AND DATALENGTH(v.created_at) > 0),
                                     1, 0)),
    ('data_version', v.data_version, IIF(DATALENGTH(v.data_version) > 0, 1, 0))
) AS c (name, value, is_ok)
WHERE c.is_ok = 0
ORDER BY r.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

SELECT TOP (1) @bad = CONCAT('transactions ', v.event_id, '|', v.item,
                             ': 같은 키로 내용이 다른 행이 왔는데 이를 거르는 규칙이 없다')
FROM #transaction AS r
JOIN src.transactions AS v ON v.seq = r.seq
JOIN src.transactions AS f ON f.seq = r.first_seq
WHERE r.seq <> r.first_seq
  AND clean.to_integer(v.amount_krw) <> clean.to_integer(f.amount_krw)
ORDER BY r.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

INSERT INTO clean.transactions WITH (TABLOCK)
    (seq, event_id, item, amount_krw, as_of_date, source_system, load_batch_id, created_at,
     data_version)
SELECT v.seq, v.event_id, v.item, clean.to_integer(v.amount_krw), v.as_of_date, v.source_system,
       v.load_batch_id, v.created_at, v.data_version
FROM #transaction AS r
JOIN src.transactions AS v ON v.seq = r.seq
WHERE r.seq = r.first_seq;

INSERT INTO clean.resends (source_table, row_key, load_batch_id, loaded_at)
SELECT 'transactions', CONCAT(v.event_id, '|', v.item), v.load_batch_id, v.created_at
FROM #transaction AS r
JOIN src.transactions AS v ON v.seq = r.seq
WHERE r.seq <> r.first_seq
ORDER BY r.seq;
GO

-- ================================================================ 주인 없는 행
-- 담보의 계약과 거래의 사건은 통과했거나 격리되어 있어야 한다. 격리된 계약의 담보와 격리된 사건의
-- 거래는 통과로 남고, 마감은 격리 행 때문에 보류가 된다.
DECLARE @bad nvarchar(2048), @rows int, @first int;

SELECT @rows = COUNT(*), @first = MIN(v.seq)
FROM clean.coverages AS v
WHERE NOT EXISTS (SELECT 1 FROM clean.contracts AS p
                  WHERE CAST(p.policy_id AS varbinary(400)) = CAST(v.policy_id AS varbinary(400)))
  AND NOT EXISTS (SELECT 1 FROM clean.quarantine AS q
                  WHERE q.source_table = 'contracts'
                    AND CAST(q.row_key AS varbinary(400)) = CAST(v.policy_id AS varbinary(400)));
IF @rows > 0
BEGIN
    SELECT @bad = CONCAT('coverages: 원천에 없는 계약을 가리키는 행이 ', @rows, '행 있다(첫 행 ',
                         policy_id, '|', coverage_id, ')')
    FROM clean.coverages WHERE seq = @first;
    EXEC clean.stop_load @bad;
END;

SELECT @rows = COUNT(*), @first = MIN(v.seq)
FROM clean.transactions AS v
WHERE NOT EXISTS (SELECT 1 FROM clean.events AS p
                  WHERE CAST(p.event_id AS varbinary(400)) = CAST(v.event_id AS varbinary(400)))
  AND NOT EXISTS (SELECT 1 FROM clean.quarantine AS q
                  WHERE q.source_table = 'events'
                    AND CAST(q.row_key AS varbinary(400)) = CAST(v.event_id AS varbinary(400)));
IF @rows > 0
BEGIN
    SELECT @bad = CONCAT('transactions: 원천에 없는 사건을 가리키는 행이 ', @rows, '행 있다(첫 행 ',
                         event_id, '|', item, ')')
    FROM clean.transactions WHERE seq = @first;
    EXEC clean.stop_load @bad;
END;
GO

-- ================================================================ 마감 목록
-- 통제 파일이라 규칙도 격리도 없다. 행마다 값을 검사해 하나라도 잘못되었으면 멈춘다.
DECLARE @bad nvarchar(2048);
SELECT TOP (1) @bad = CONCAT('closes ', clean.short_key(v.close_id),
                             ': ', c.name, '의 값 ''', c.value, '''은 비어 있거나 허용하지 않는 값이다')
FROM src.closes AS v
CROSS APPLY (VALUES
    ('close_id', v.close_id, IIF(TRIM(v.close_id) <> '', 1, 0)),
    ('as_of_date', v.as_of_date, clean.is_date(v.as_of_date)),
    ('close_type', v.close_type,
        IIF(v.close_type IN ('initial', 'reclose') AND DATALENGTH(v.close_type) = 7, 1, 0)),
    ('cutoff_at', v.cutoff_at, IIF(clean.to_kst(v.cutoff_at) IS NOT NULL, 1, 0)),
    ('data_version', v.data_version, IIF(TRIM(v.data_version) <> '', 1, 0)),
    ('observation_start', v.observation_start, clean.is_date(v.observation_start))
) AS c (name, value, is_ok)
WHERE c.is_ok = 0
ORDER BY v.seq;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

SELECT TOP (1) @bad = CONCAT('closes ', MIN(close_id), ': 같은 close_id가 둘 이상 있다')
FROM src.closes
GROUP BY CAST(close_id AS varbinary(400))
HAVING COUNT(*) > 1;
IF @bad IS NOT NULL EXEC clean.stop_load @bad;

INSERT INTO clean.closes
    (seq, close_id, as_of_date, close_type, cutoff_at, data_version, observation_start)
SELECT seq, close_id, as_of_date, close_type, cutoff_at, data_version, observation_start
FROM src.closes;
GO
