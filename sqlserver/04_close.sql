-- 분기 마감(calc). 통과한 사건으로 마감본, 증감, 재마감 차이를 만든다.
--
--   calc.closes        마감 목록. 직전 마감과 견줄 1차 마감을 미리 찾아 둔다
--   calc.snapshots     마감본. 평가일에 가입이 반영된 계약마다 한 행
--   calc.rollforward   증감. 기초에서 기말까지 무엇이 얼마나 바꿨는가
--   calc.reclose_diff  1차 마감과 재마감이 다른 계약, 그 차이를 만든 늦은 사건
--
-- 기말은 평가일까지의 사건에서 마지막 상태를 읽은 것이고(calc.status), 증감은 기간 중 사건을 순서대로
-- 적용하며 센 것이다(calc.period_movements). 기말 - 기초로 증감을 구하지 않는다. 사건의 순서와 효과도
-- 양쪽에 따로 적었다. 그래서 한쪽만 기간 중 사건을 잘못 다뤄 건수나 보험료 합계가 달라지면
-- "기초 + 증감 = 기말"이 어긋나 마감이 멈춘다.
--
-- 이 검사로 드러나지 않는 것도 있다. 두 계산은 통과한 사건, 계약 보험료, 마감 시각을 함께 쓰고,
-- 재생의 출발 상태와 전기 정정은 마감본처럼 calc.status로 구한다. 여기가 틀리거나 양쪽을 똑같이
-- 틀리게 적으면 증감은 맞을 수 있다. 직전 마감이 없는 첫 마감에는 증감이 없어 검사도 없다. 그런
-- 잘못은 SQLite 결과와 견주는 sqlserver.py verify로 찾는다.
--
-- 마감 시각이 지나 적재된 사건은 그 마감에 넣지 않는다. 시각은 모두 YYYY-MM-DDThh:mm:ss+09:00이라
-- 글자로 견주어도 된다. 계약은 업무 번호(policy_id) 대신 clean.contracts.seq로 잇는다.
CREATE SCHEMA calc;
GO

-- ================================================================ 기준표
-- 마감본이 보는 사건 종류. 같은 날 여러 사건이 있으면 same_day_order가 작은 것부터 적용한다.
-- in_force_after는 적용한 뒤 유지(1)인지 소멸(0)인지이고, 유지 여부와 무관한 사건은 NULL이다.
-- 증감 재생(calc.period_movements)은 이 표를 읽지 않고 순서와 효과를 스스로 적는다. 하나로 합치면
-- 여기의 잘못이 양쪽에 똑같이 들어가 증감 검사로 드러나지 않는다.
CREATE TABLE calc.event_types (
    event_type varchar(13) NOT NULL PRIMARY KEY,
    same_day_order int NOT NULL UNIQUE,
    in_force_after bit NULL
);

INSERT INTO calc.event_types (event_type, same_day_order, in_force_after) VALUES
    ('issue',         0, 1),
    ('premium',       1, NULL),
    ('paid_up',       2, NULL),
    ('reinstatement', 3, 1),
    ('lapse',         4, 0),
    ('surrender',     5, 0),
    ('death',         6, 0),
    ('maturity',      7, 0);

-- 증감표의 항목. 건수와 보험료는 유출도 양수로 적고, 더할지 뺄지는 sign이 정한다.
-- 정정(prior_correction)만 음수일 수 있다.
CREATE TABLE calc.movements (
    movement_no int NOT NULL PRIMARY KEY,
    movement varchar(16) NOT NULL UNIQUE,
    sign int NOT NULL
);

INSERT INTO calc.movements (movement_no, movement, sign) VALUES
    ( 1, 'opening',          1), ( 2, 'prior_correction', 1),
    ( 3, 'new',              1), ( 4, 'reinstatement',    1),
    ( 5, 'surrender',       -1), ( 6, 'lapse',           -1),
    ( 7, 'death',           -1), ( 8, 'maturity',        -1),
    ( 9, 'paid_up',         -1),                        -- 건수는 그대로이고 보험료만 빠진다
    (10, 'closing',          0);                        -- 검사할 답이라 더하지 않는다

-- ================================================================ 결과표
-- close_no는 평가일, 마감 시각, 마감 번호 순이다. 결과 파일의 순서도 이것을 따른다.
CREATE TABLE calc.closes (
    close_no int NOT NULL PRIMARY KEY,
    close_id varchar(400) NOT NULL,
    as_of_date date NOT NULL,
    close_type varchar(7) NOT NULL,
    cutoff_at varchar(25) NOT NULL,             -- 한국 시각
    data_version varchar(400) NOT NULL,
    observation_start date NOT NULL,
    previous_no int NULL REFERENCES calc.closes (close_no),   -- 증감의 기초. 첫 마감이면 NULL
    initial_no int NULL REFERENCES calc.closes (close_no),    -- 재마감과 견줄 1차 마감
    source_rows int NULL,                       -- 마감 시각까지 적재된 원천 행과 그 처리 결과
    passed_rows int NULL,
    quarantined_rows int NULL,
    closed_at datetime2(0) NULL                 -- 마감본을 저장한 때(서버 시계). 비어 있으면 아직이다
);

CREATE TABLE calc.snapshots (
    close_no int NOT NULL REFERENCES calc.closes (close_no),
    contract_seq int NOT NULL REFERENCES clean.contracts (seq),
    in_force bit NOT NULL,
    paying bit NOT NULL,
    monthly_premium_krw bigint NOT NULL,        -- 납입 중일 때 계약 보험료, 아니면 0
    PRIMARY KEY (close_no, contract_seq)
);

CREATE TABLE calc.rollforward (
    close_no int NOT NULL REFERENCES calc.closes (close_no),
    movement varchar(16) NOT NULL REFERENCES calc.movements (movement),
    contract_count int NOT NULL,
    premium_krw decimal(38, 0) NOT NULL,
    PRIMARY KEY (close_no, movement)
);

CREATE TABLE calc.reclose_diff (
    close_no int NOT NULL REFERENCES calc.closes (close_no),            -- 재마감
    contract_seq int NOT NULL REFERENCES clean.contracts (seq),
    initial_in_force bit NOT NULL,
    reclose_in_force bit NOT NULL,
    initial_premium bigint NOT NULL,
    reclose_premium bigint NOT NULL,
    cause_event_ids varchar(max) NOT NULL,
    PRIMARY KEY (close_no, contract_seq)
);

-- 사건의 대부분인 보험료 납입은 상태를 바꾸지 않는다. 상태를 볼 때는 나머지만 읽는다.
CREATE INDEX events_state ON clean.events (contract_seq, event_date)
    INCLUDE (event_type, event_id, loaded_at) WHERE event_type <> 'premium';
GO

-- 마감할 수 없어 멈춘다. 입력이 아니라 계산이 어긋난 경우라 clean.stop_load와 번호가 다르다.
CREATE PROCEDURE calc.stop_close @message nvarchar(max) AS
BEGIN
    DECLARE @text nvarchar(2048) = REPLACE(LEFT(@message, 1000), N'%', N'%%');
    THROW 50002, @text, 1;
END;
GO

-- ================================================================ 계약 상태
-- @cutoff까지 적재된 사건으로 본 @as_of의 계약 상태. 보험료 납입 말고 사건이 있는 계약마다 한 행이다.
--   issued    가입 사건이 있다
--   in_force  유지 중이다. 소멸 사건(해약·실효·사망·만기)이 없거나, 소멸과 부활 가운데 마지막이 부활이다
--   paid_up   납입이 끝났다
CREATE FUNCTION calc.status (@as_of date, @cutoff varchar(25)) RETURNS TABLE AS RETURN
WITH applied AS (
    SELECT e.contract_seq, e.event_type, t.in_force_after,
           -- 소멸과 부활만 따로 뒤에서부터 센다. 1번이 마지막 변동이다
           CASE WHEN e.event_type NOT IN ('issue', 'paid_up') THEN
               ROW_NUMBER() OVER (
                   PARTITION BY e.contract_seq, IIF(e.event_type IN ('issue', 'paid_up'), 0, 1)
                   ORDER BY e.event_date DESC, t.same_day_order DESC) END AS from_last
    FROM clean.events AS e
    JOIN calc.event_types AS t ON t.event_type = e.event_type
    WHERE e.event_type <> 'premium' AND e.event_date <= @as_of AND e.loaded_at <= @cutoff
),
state AS (
    SELECT contract_seq,
           MAX(IIF(event_type = 'issue', 1, 0)) AS issued,
           MAX(IIF(event_type = 'paid_up', 1, 0)) AS paid_up,
           MAX(CASE WHEN from_last = 1 THEN CAST(in_force_after AS int) END) AS last_change
    FROM applied
    GROUP BY contract_seq
)
SELECT contract_seq, CAST(issued AS bit) AS issued,
       CAST(IIF(issued = 1 AND COALESCE(last_change, 1) = 1, 1, 0) AS bit) AS in_force,
       CAST(paid_up AS bit) AS paid_up
FROM state;
GO

-- ================================================================ 마감 준비
-- 마감 목록에 순서를 매기고, 증감의 기초와 재마감의 비교 대상을 찾는다. 이미 했으면 그대로 둔다.
CREATE PROCEDURE calc.plan_closes AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;              -- 멈추면 목록을 되돌린다. 반쯤 준비된 목록으로 마감하지 않는다
    IF EXISTS (SELECT 1 FROM calc.closes) RETURN;

    BEGIN TRANSACTION;
    INSERT INTO calc.closes (close_no, close_id, as_of_date, close_type, cutoff_at, data_version,
                             observation_start)
    SELECT ROW_NUMBER() OVER (ORDER BY as_of_date, CAST(cutoff_at AS varbinary(25)),
                                       CAST(close_id AS varbinary(400))),
           close_id, as_of_date, close_type, clean.to_kst(cutoff_at), data_version,
           observation_start
    FROM clean.closes;

    IF (SELECT COUNT(DISTINCT observation_start) FROM calc.closes) > 1
        EXEC clean.stop_load N'closes: observation_start가 하나가 아니다';

    -- 재마감은 같은 평가일의 1차 마감 하나와 견준다. 둘이면 어느 쪽이 기준인지 알 수 없다
    DECLARE @bad nvarchar(2048);
    SELECT TOP (1) @bad = CONCAT('closes: ', r.as_of_date, '의 1차 마감이 둘 이상이다')
    FROM calc.closes AS r
    WHERE r.close_type = 'reclose'
      AND (SELECT COUNT(*) FROM calc.closes AS i
           WHERE i.close_type = 'initial' AND i.as_of_date = r.as_of_date) > 1
    ORDER BY r.close_no;
    IF @bad IS NOT NULL EXEC clean.stop_load @bad;

    UPDATE c SET
        -- 기초는 평가일이 앞선 같은 종류의 마감 가운데 가장 늦은 것이다
        previous_no = (SELECT TOP (1) p.close_no FROM calc.closes AS p
                       WHERE p.close_type = c.close_type AND p.as_of_date < c.as_of_date
                       ORDER BY p.as_of_date DESC, p.cutoff_at DESC, p.close_no),
        initial_no = (SELECT i.close_no FROM calc.closes AS i
                      WHERE c.close_type = 'reclose' AND i.close_type = 'initial'
                        AND i.as_of_date = c.as_of_date)
    FROM calc.closes AS c;
    COMMIT;
END;
GO

-- 마감 시각까지 적재된 원천 행을 세고, 통과와 격리로 나눠 센다. 세 수를 서로 다른 표에서 세어야
-- 원천 = 통과 + 격리가 검사가 된다. 재전송은 통과로 센다.
CREATE PROCEDURE calc.count_rows AS
BEGIN
    SET NOCOUNT ON;
    IF NOT EXISTS (SELECT 1 FROM calc.closes WHERE closed_at IS NULL) RETURN;
    -- 적재 시각이 같은 행을 먼저 묶어 큰 표를 마감마다 다시 읽지 않는다.
    -- 격리된 행의 적재 시각은 모양이 틀릴 수 있어 바이트로 견준다.
    SELECT kind, loaded_at, COUNT(*) AS row_count
    INTO #loaded
    FROM (
        SELECT 'source' AS kind, CAST(created_at AS varbinary(400)) AS loaded_at FROM src.contracts
        UNION ALL SELECT 'source', CAST(created_at AS varbinary(400)) FROM src.coverages
        UNION ALL SELECT 'source', CAST(loaded_at AS varbinary(400)) FROM src.events
        UNION ALL SELECT 'source', CAST(created_at AS varbinary(400)) FROM src.transactions
        UNION ALL SELECT 'passed', CAST(created_at AS varbinary(400)) FROM clean.contracts
        UNION ALL SELECT 'passed', CAST(created_at AS varbinary(400)) FROM clean.coverages
        UNION ALL SELECT 'passed', CAST(loaded_at AS varbinary(400)) FROM clean.events
        UNION ALL SELECT 'passed', CAST(created_at AS varbinary(400)) FROM clean.transactions
        UNION ALL SELECT 'passed', CAST(loaded_at AS varbinary(400)) FROM clean.resends
        UNION ALL SELECT 'quarantined', CAST(loaded_at AS varbinary(400)) FROM clean.quarantine
    ) AS every_row
    GROUP BY kind, loaded_at;

    UPDATE c SET source_rows = n.source_rows, passed_rows = n.passed_rows,
                 quarantined_rows = n.quarantined_rows
    FROM calc.closes AS c
    CROSS APPLY (
        SELECT COALESCE(SUM(IIF(l.kind = 'source', l.row_count, 0)), 0) AS source_rows,
               COALESCE(SUM(IIF(l.kind = 'passed', l.row_count, 0)), 0) AS passed_rows,
               COALESCE(SUM(IIF(l.kind = 'quarantined', l.row_count, 0)), 0) AS quarantined_rows
        FROM #loaded AS l
        WHERE l.loaded_at <= CAST(c.cutoff_at AS varbinary(25))
    ) AS n
    WHERE c.closed_at IS NULL;
END;
GO

-- ================================================================ 마감본
-- 마감본을 한 번만 만든다. 이미 있으면 그 뒤에 사건이 더 들어왔어도 저장된 것을 그대로 둔다.
CREATE PROCEDURE calc.make_snapshot @close_no int AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    DECLARE @as_of date, @cutoff varchar(25);
    SELECT @as_of = as_of_date, @cutoff = cutoff_at
    FROM calc.closes WHERE close_no = @close_no AND closed_at IS NULL;
    IF @as_of IS NULL RETURN;

    BEGIN TRANSACTION;
    -- 보험료는 계약의 한 값이다. 담보가 둘이어도 한 번만 센다
    INSERT INTO calc.snapshots (close_no, contract_seq, in_force, paying, monthly_premium_krw)
    SELECT @close_no, s.contract_seq, s.in_force, p.paying,
           IIF(p.paying = 1, c.monthly_premium_krw, 0)
    FROM calc.status(@as_of, @cutoff) AS s
    JOIN clean.contracts AS c ON c.seq = s.contract_seq
    CROSS APPLY (SELECT CAST(IIF(s.in_force = 1 AND s.paid_up = 0, 1, 0) AS bit)) AS p (paying)
    WHERE s.issued = 1;

    UPDATE calc.closes SET closed_at = SYSDATETIME() WHERE close_no = @close_no;
    COMMIT;
END;
GO

-- ================================================================ 증감
-- 직전 평가일 다음 날부터 이번 평가일까지의 사건을 계약마다 순서대로 적용해, 실제로 상태를 바꾼
-- 사건만 돌려준다. 이미 유지 중인 계약의 부활이나 이미 끝난 계약의 종료는 증감이 아니다.
-- 출발 상태는 이번 마감 시각까지 알려진 사건으로 다시 본 직전 평가일의 상태다.
CREATE FUNCTION calc.period_movements (@previous_as_of date, @as_of date, @cutoff varchar(25))
RETURNS TABLE AS RETURN
-- 재생이 쓰는 같은 날 순서, 적용한 뒤의 유지 여부, 증감표의 항목. 마감본의 calc.event_types와 일부러
-- 따로 적는다. 보험료 납입은 증감이 아니다
WITH replay_rules AS (
    SELECT event_type, apply_order, leaves_in_force, movement
    FROM (VALUES
        ('issue',         0, 1,    'new'),
        ('premium',       1, NULL, NULL),
        ('paid_up',       2, NULL, 'paid_up'),
        ('reinstatement', 3, 1,    'reinstatement'),
        ('lapse',         4, 0,    'lapse'),
        ('surrender',     5, 0,    'surrender'),
        ('death',         6, 0,    'death'),
        ('maturity',      7, 0,    'maturity')
    ) AS v (event_type, apply_order, leaves_in_force, movement)
),
period_events AS (
    SELECT e.contract_seq, e.event_id, e.event_type, r.movement, r.leaves_in_force,
           COALESCE(s.issued, 0) AS issued_at_start, COALESCE(s.in_force, 0) AS in_force_at_start,
           COALESCE(s.paid_up, 0) AS paid_up_at_start,
           ROW_NUMBER() OVER (PARTITION BY e.contract_seq
                              ORDER BY e.event_date, r.apply_order,
                                       CAST(e.event_id AS varbinary(400))) AS event_no
    FROM clean.events AS e
    JOIN replay_rules AS r ON r.event_type = e.event_type
    LEFT JOIN calc.status(@previous_as_of, @cutoff) AS s ON s.contract_seq = e.contract_seq
    WHERE e.event_type <> 'premium' AND e.event_date > @previous_as_of
      AND e.event_date <= @as_of AND e.loaded_at <= @cutoff
),
-- 이 사건 앞에 가입과 납입완료가 있었는가
earlier AS (
    SELECT *,
           IIF(issued_at_start = 1 OR MAX(IIF(event_type = 'issue', 1, 0)) OVER before_this = 1,
               1, 0) AS issued_before,
           IIF(paid_up_at_start = 1 OR MAX(IIF(event_type = 'paid_up', 1, 0)) OVER before_this = 1,
               1, 0) AS paid_up_before
    FROM period_events
    WINDOW before_this AS (PARTITION BY contract_seq ORDER BY event_no
                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING)
),
-- 이 사건이 계약을 어떤 상태로 두는가. 두 번째 가입과 가입 전의 부활은 아무것도 바꾸지 않는다
effect AS (
    SELECT *, CASE WHEN event_type = 'issue' AND issued_before = 1 THEN NULL
                   WHEN event_type = 'reinstatement' AND issued_before = 0 THEN NULL
                   ELSE leaves_in_force END AS sets_in_force
    FROM earlier
),
-- 이 사건 직전에 유지 중이었는가. 상태를 정한 마지막 사건을 따르고, 없으면 출발 상태다
replayed AS (
    SELECT *, COALESCE(LAST_VALUE(sets_in_force) IGNORE NULLS OVER (
                           PARTITION BY contract_seq ORDER BY event_no
                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),
                       in_force_at_start) AS in_force_before
    FROM effect
)
SELECT r.contract_seq, r.event_id, r.movement,
       IIF(r.event_type = 'paid_up', 0, 1) AS contract_count,       -- 납입완료는 계약이 남는다
       IIF(r.paid_up_before = 1, 0, c.monthly_premium_krw) AS premium_krw
FROM replayed AS r
JOIN clean.contracts AS c ON c.seq = r.contract_seq
WHERE r.sets_in_force <> r.in_force_before
   OR (r.event_type = 'paid_up' AND r.in_force_before = 1 AND r.paid_up_before = 0);
GO

-- 증감표를 만들고 기초 + 증감 = 기말인지 확인한다. 어긋나면 저장하지 않고 멈춘다.
CREATE PROCEDURE calc.make_rollforward @close_no int AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    DECLARE @close_id varchar(400), @as_of date, @cutoff varchar(25), @previous_no int,
            @previous_as_of date, @previous_cutoff varchar(25);
    SELECT @close_id = c.close_id, @as_of = c.as_of_date, @cutoff = c.cutoff_at,
           @previous_no = p.close_no, @previous_as_of = p.as_of_date, @previous_cutoff = p.cutoff_at
    FROM calc.closes AS c
    JOIN calc.closes AS p ON p.close_no = c.previous_no
    WHERE c.close_no = @close_no;
    -- 견줄 직전 마감이 없거나 이미 만들었다
    IF @previous_no IS NULL
       OR EXISTS (SELECT 1 FROM calc.rollforward WHERE close_no = @close_no) RETURN;

    SELECT m.movement_no, m.movement, m.sign, COALESCE(v.contract_count, 0) AS contract_count,
           COALESCE(v.premium_krw, 0) AS premium_krw
    INTO #rollforward
    FROM calc.movements AS m
    LEFT JOIN (
        -- 기초와 기말: 저장된 마감본
        SELECT IIF(close_no = @close_no, 'closing', 'opening') AS movement,
               SUM(CAST(in_force AS int)) AS contract_count,
               SUM(CAST(monthly_premium_krw AS decimal(38, 0))) AS premium_krw
        FROM calc.snapshots
        WHERE close_no IN (@previous_no, @close_no)
        GROUP BY close_no
        UNION ALL
        -- 전기 정정: 직전 평가일까지 일어났지만 직전 마감 뒤에 적재된 사건이 있는 계약만 다시 본다.
        -- 마감 시각이 거꾸로인 목록에서는 직전 마감에만 들어간 사건을 도로 뺀다
        SELECT 'prior_correction',
               SUM(COALESCE(CAST(s.in_force AS int), 0) - COALESCE(CAST(o.in_force AS int), 0)),
               SUM(CAST(IIF(s.in_force = 1 AND s.paid_up = 0, c.monthly_premium_krw, 0)
                        AS decimal(38, 0)) - COALESCE(o.monthly_premium_krw, 0))
        FROM (SELECT DISTINCT contract_seq FROM clean.events
              WHERE event_type <> 'premium' AND event_date <= @previous_as_of
                AND loaded_at > LEAST(@previous_cutoff, @cutoff)
                AND loaded_at <= GREATEST(@previous_cutoff, @cutoff)) AS late
        JOIN clean.contracts AS c ON c.seq = late.contract_seq
        LEFT JOIN calc.status(@previous_as_of, @cutoff) AS s ON s.contract_seq = late.contract_seq
        LEFT JOIN calc.snapshots AS o
            ON o.close_no = @previous_no AND o.contract_seq = late.contract_seq
        UNION ALL
        -- 기간 증감: 사건을 순서대로 적용해 상태를 바꾼 것만 센다
        SELECT movement, SUM(contract_count), SUM(CAST(premium_krw AS decimal(38, 0)))
        FROM calc.period_movements(@previous_as_of, @as_of, @cutoff)
        GROUP BY movement
    ) AS v ON v.movement = m.movement;

    DECLARE @bad nvarchar(2048);
    SELECT @bad = CONCAT(clean.short_key(@close_id), ': 증감이 맞지 않는다. 기초와 증감의 합 ',
                         r.contract_count, '건 ', r.premium_krw, '원, 기말 ',
                         c.contract_count, '건 ', c.premium_krw, '원')
    FROM (SELECT SUM(sign * contract_count) AS contract_count,
                 SUM(sign * premium_krw) AS premium_krw FROM #rollforward) AS r
    JOIN #rollforward AS c ON c.movement = 'closing'
    WHERE r.contract_count <> c.contract_count OR r.premium_krw <> c.premium_krw;
    IF @bad IS NOT NULL EXEC calc.stop_close @bad;

    INSERT INTO calc.rollforward (close_no, movement, contract_count, premium_krw)
    SELECT @close_no, movement, contract_count, premium_krw FROM #rollforward;
END;
GO

-- ================================================================ 재마감 차이
-- 1차 마감본과 재마감본에서 유지 여부나 보험료가 다른 계약. 한쪽에만 있는 계약은 없는 쪽을 유지 아님,
-- 보험료 0으로 본다. 원인은 평가일까지 일어나 1차 마감 뒤, 재마감까지 적재된 그 계약의 사건이다.
CREATE PROCEDURE calc.make_reclose_diff @close_no int AS
BEGIN
    SET NOCOUNT ON;
    SET XACT_ABORT ON;
    DECLARE @initial_no int, @as_of date, @initial_cutoff varchar(25), @cutoff varchar(25);
    SELECT @initial_no = i.close_no, @as_of = c.as_of_date, @initial_cutoff = i.cutoff_at,
           @cutoff = c.cutoff_at
    FROM calc.closes AS c
    JOIN calc.closes AS i ON i.close_no = c.initial_no
    WHERE c.close_no = @close_no;
    IF @initial_no IS NULL
       OR EXISTS (SELECT 1 FROM calc.reclose_diff WHERE close_no = @close_no) RETURN;

    SELECT COALESCE(i.contract_seq, r.contract_seq) AS contract_seq,
           COALESCE(i.in_force, 0) AS initial_in_force, COALESCE(r.in_force, 0) AS reclose_in_force,
           COALESCE(i.monthly_premium_krw, 0) AS initial_premium,
           COALESCE(r.monthly_premium_krw, 0) AS reclose_premium
    INTO #changed
    FROM (SELECT * FROM calc.snapshots WHERE close_no = @initial_no) AS i
    FULL JOIN (SELECT * FROM calc.snapshots WHERE close_no = @close_no) AS r
        ON r.contract_seq = i.contract_seq
    WHERE COALESCE(i.in_force, 0) <> COALESCE(r.in_force, 0)
       OR COALESCE(i.monthly_premium_krw, 0) <> COALESCE(r.monthly_premium_krw, 0);

    INSERT INTO calc.reclose_diff (close_no, contract_seq, initial_in_force, reclose_in_force,
                                   initial_premium, reclose_premium, cause_event_ids)
    SELECT @close_no, d.contract_seq, d.initial_in_force, d.reclose_in_force, d.initial_premium,
           d.reclose_premium, COALESCE(late.event_ids, '')
    FROM #changed AS d
    LEFT JOIN (
        SELECT e.contract_seq,
               STRING_AGG(CAST(e.event_id AS varchar(max)), ';') WITHIN GROUP (
                   ORDER BY e.event_date, t.same_day_order,
                            CAST(e.event_id AS varbinary(400))) AS event_ids
        FROM clean.events AS e
        JOIN calc.event_types AS t ON t.event_type = e.event_type
        WHERE e.event_date <= @as_of AND e.loaded_at > @initial_cutoff AND e.loaded_at <= @cutoff
          AND e.contract_seq IN (SELECT contract_seq FROM #changed)
        GROUP BY e.contract_seq
    ) AS late ON late.contract_seq = d.contract_seq;
END;
GO

-- ================================================================ 마감 실행
-- 마감 목록의 모든 마감을 실행한다. 다시 불러도 이미 마감한 것은 바뀌지 않는다.
CREATE PROCEDURE calc.run_closes AS
BEGIN
    SET NOCOUNT ON;
    EXEC calc.plan_closes;
    EXEC calc.count_rows;

    -- 증감과 차이는 다른 마감본을 읽으므로 마감본을 모두 만든 다음에 한다
    DECLARE @close_no int, @last int = (SELECT MAX(close_no) FROM calc.closes);
    SET @close_no = 1;
    WHILE @close_no <= @last
    BEGIN
        EXEC calc.make_snapshot @close_no;
        SET @close_no += 1;
    END;
    SET @close_no = 1;
    WHILE @close_no <= @last
    BEGIN
        EXEC calc.make_rollforward @close_no;
        EXEC calc.make_reclose_diff @close_no;
        SET @close_no += 1;
    END;
END;
GO
