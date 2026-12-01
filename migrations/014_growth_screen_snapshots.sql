-- User-scoped saved Growth screen results and their run metadata.
CREATE TABLE IF NOT EXISTS growth_screen_snapshots (
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  run_id TEXT NOT NULL,
  name TEXT NOT NULL,
  run_at TIMESTAMPTZ NOT NULL,
  saved_at TIMESTAMPTZ NOT NULL,
  report JSONB NOT NULL,
  PRIMARY KEY (user_id, run_id)
);

CREATE INDEX IF NOT EXISTS idx_growth_screen_snapshots_user_run
  ON growth_screen_snapshots (user_id, run_at DESC);
