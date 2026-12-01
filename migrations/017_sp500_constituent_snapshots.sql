CREATE TABLE IF NOT EXISTS sp500_constituent_snapshots (
  snapshot_id TEXT PRIMARY KEY,
  captured_at TIMESTAMPTZ NOT NULL,
  source TEXT NOT NULL,
  source_updated_at TIMESTAMPTZ NOT NULL,
  membership_hash TEXT NOT NULL,
  symbol_count INTEGER NOT NULL,
  symbols JSONB NOT NULL,
  history_status TEXT NOT NULL DEFAULT 'pending',
  history_summary JSONB
);

CREATE INDEX IF NOT EXISTS idx_sp500_constituent_snapshots_captured
  ON sp500_constituent_snapshots (captured_at DESC);

CREATE INDEX IF NOT EXISTS idx_sp500_constituent_snapshots_membership
  ON sp500_constituent_snapshots (membership_hash, history_status);
