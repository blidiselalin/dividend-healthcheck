-- Saved broker schedules are kept apart from confirmed dividend cash.
CREATE TABLE IF NOT EXISTS ibkr_dividend_accruals (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    broker_account TEXT NOT NULL,
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    accruals_json TEXT NOT NULL,
    PRIMARY KEY (user_id, broker_account)
);
