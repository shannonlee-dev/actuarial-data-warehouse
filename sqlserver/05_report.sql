-- 보고(report). 결과 CSV와 열 이름, 열 순서가 같은 뷰다.
--
-- 맨 앞의 row_no는 파일에 적는 순서이고 CSV에는 쓰지 않는다. 뷰는 행의 순서를 약속하지 않으므로
-- ORDER BY row_no로 읽는다. 글자는 바이트로 견주어 차례를 정한다.
CREATE SCHEMA report;
GO

-- close_summary.csv: 마감마다 한 행. 마감 시각까지 격리된 행이 하나라도 있으면 보류다.
CREATE VIEW report.close_summary AS
SELECT c.close_no AS row_no, c.close_id, c.as_of_date, c.close_type, c.cutoff_at,
       IIF(c.quarantined_rows > 0, '보류', '확정') AS status,
       c.source_rows, c.passed_rows, c.quarantined_rows, s.in_force, s.paying, s.paying_premium_krw
FROM calc.closes AS c
CROSS APPLY (
    SELECT COALESCE(SUM(CAST(in_force AS int)), 0) AS in_force,
           COALESCE(SUM(CAST(paying AS int)), 0) AS paying,
           COALESCE(SUM(CAST(monthly_premium_krw AS decimal(38, 0))), 0) AS paying_premium_krw
    FROM calc.snapshots WHERE close_no = c.close_no
) AS s;
GO

-- rollforward.csv: 직전 마감이 있는 마감마다 기초에서 기말까지 열 행
CREATE VIEW report.rollforward AS
SELECT ROW_NUMBER() OVER (ORDER BY CAST(c.close_id AS varbinary(400)), m.movement_no) AS row_no,
       c.close_id, r.movement, r.contract_count AS [count], r.premium_krw
FROM calc.rollforward AS r
JOIN calc.closes AS c ON c.close_no = r.close_no
JOIN calc.movements AS m ON m.movement = r.movement;
GO

-- reclose_diff.csv: 1차 마감과 재마감이 다른 계약
CREATE VIEW report.reclose_diff AS
SELECT ROW_NUMBER() OVER (ORDER BY CAST(c.close_id AS varbinary(400)),
                                   CAST(p.policy_id AS varbinary(400))) AS row_no,
       c.as_of_date, p.policy_id, d.initial_in_force, d.reclose_in_force, d.initial_premium,
       d.reclose_premium, d.cause_event_ids
FROM calc.reclose_diff AS d
JOIN calc.closes AS c ON c.close_no = d.close_no
JOIN clean.contracts AS p ON p.seq = d.contract_seq;
GO

-- quarantine.csv: 격리된 행의 원문과 사유
CREATE VIEW report.quarantine AS
SELECT ROW_NUMBER() OVER (ORDER BY source_table, CAST(row_key AS varbinary(400)),
                                   CAST(loaded_at AS varbinary(400)), rule_name,
                                   quarantine_id) AS row_no,
       source_table, row_key, load_batch_id, loaded_at, rule_name AS [rule], reason, raw_json
FROM clean.quarantine;
GO

-- handoff_events.csv: 경험분석에 넘기는 사건. 마지막 재마감까지 적재된 사건 전체에 계약 속성, 관찰
-- 기간, 데이터 버전을 붙인다. 재마감이 없으면 마지막 마감을 쓴다. 관찰 종료일은 마지막 평가일이다.
CREATE VIEW report.handoff_events AS
WITH last_close AS (
    SELECT TOP (1) cutoff_at, data_version, observation_start,
           (SELECT MAX(as_of_date) FROM calc.closes) AS observation_end
    FROM calc.closes
    ORDER BY IIF(close_type = 'reclose', 0, 1), cutoff_at DESC, close_no
)
SELECT ROW_NUMBER() OVER (ORDER BY CAST(e.event_id AS varbinary(400))) AS row_no,
       e.event_id, e.policy_id, e.event_type, e.event_date, e.loaded_at,
       COALESCE(e.cause, '') AS cause, c.issue_date, c.birth_date, c.sex, c.entry_age, c.channel,
       c.pricing_basis, c.monthly_premium_krw, l.observation_start, l.observation_end,
       l.data_version
FROM clean.events AS e
JOIN clean.contracts AS c ON c.seq = e.contract_seq
CROSS JOIN last_close AS l
WHERE e.loaded_at <= l.cutoff_at;
GO

-- snapshot_<close_id>.csv: 마감본 하나. 마감 번호를 받아야 해서 뷰 대신 함수다.
CREATE FUNCTION report.snapshot (@close_no int) RETURNS TABLE AS RETURN
SELECT ROW_NUMBER() OVER (ORDER BY CAST(c.policy_id AS varbinary(400))) AS row_no,
       c.policy_id, s.in_force, s.paying, s.monthly_premium_krw
FROM calc.snapshots AS s
JOIN clean.contracts AS c ON c.seq = s.contract_seq
WHERE s.close_no = @close_no;
GO
