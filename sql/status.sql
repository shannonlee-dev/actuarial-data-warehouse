-- 평가일 스냅샷: 계약별 (policy_id, in_force, paying, monthly_premium_krw).
-- 매개변수 :as_of('YYYY-MM-DD'), :cutoff('YYYY-MM-DDTHH:MM:SS+09:00').
--
-- 1. event_date <= :as_of이고 loaded_at <= :cutoff인 사건만 쓴다(마감 시각과 같으면 반영).
-- 2. issue가 적용된 계약만 행이 된다. 소멸한 계약도 in_force 0으로 남는다.
-- 3. 사건의 적용 순서는 (event_date, 같은 날 순위, event_id)다. 같은 날 순위는
--    issue < premium < paid_up < reinstatement < lapse < surrender < death < maturity.
-- 4. surrender·lapse·death·maturity 가운데 마지막 것이 적용되면 소멸이고, 그 뒤에
--    reinstatement가 있으면 다시 유지다.
-- 5. paid_up이 적용된 유지 계약은 납입 중이 아니다. 보험료는 납입 중일 때만 계약 보험료다.
--    계약 보험료는 contracts의 한 값이라 담보가 둘이어도 한 번만 센다.
WITH applied AS (
    SELECT policy_id,
           event_type,
           printf('%s:%d:%s', event_date,
                  CASE event_type
                      WHEN 'issue' THEN 0
                      WHEN 'premium' THEN 1
                      WHEN 'paid_up' THEN 2
                      WHEN 'reinstatement' THEN 3
                      WHEN 'lapse' THEN 4
                      WHEN 'surrender' THEN 5
                      WHEN 'death' THEN 6
                      WHEN 'maturity' THEN 7
                  END,
                  event_id) AS seq
    FROM events
    WHERE event_date <= :as_of
      AND loaded_at <= :cutoff
),
state AS (
    SELECT policy_id,
           MAX(CASE WHEN event_type IN ('surrender', 'lapse', 'death', 'maturity')
                    THEN seq END) AS last_exit,
           MAX(CASE WHEN event_type = 'reinstatement' THEN seq END) AS last_reinstatement,
           MAX(event_type = 'paid_up') AS paid_up
    FROM applied
    GROUP BY policy_id
    HAVING MAX(event_type = 'issue') = 1
),
status AS (
    SELECT policy_id,
           paid_up,
           (last_exit IS NULL OR COALESCE(last_reinstatement > last_exit, 0)) AS in_force
    FROM state
)
SELECT s.policy_id,
       s.in_force,
       (s.in_force AND NOT s.paid_up) AS paying,
       CASE WHEN s.in_force AND NOT s.paid_up THEN c.monthly_premium_krw ELSE 0 END
           AS monthly_premium_krw
FROM status AS s
JOIN contracts AS c ON c.policy_id = s.policy_id
ORDER BY s.policy_id;
