SELECT policy_id, monthly_premium_krw
FROM contracts
WHERE issue_date <= :cutoff
  AND (lapse_date IS NULL OR lapse_date > :cutoff)
ORDER BY policy_id;
