CREATE TABLE contracts (
    policy_id TEXT PRIMARY KEY,
    issue_date TEXT NOT NULL,
    lapse_date TEXT CHECK (lapse_date >= issue_date),
    monthly_premium_krw INTEGER NOT NULL CHECK (monthly_premium_krw > 0)
);

INSERT INTO contracts VALUES
    ('A', '2024-01-01', NULL, 10000),
    ('B', '2025-03-31', '2025-06-30', 20000),
    ('C', '2025-04-01', NULL, 30000);
