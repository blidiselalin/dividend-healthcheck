-- Persist execution identities for idempotent IBKR imports across statements.

ALTER TABLE purchase_journal
  ADD COLUMN IF NOT EXISTS broker_fills_json TEXT;

INSERT INTO schema_migrations (version)
VALUES ('015_purchase_journal_broker_fills')
ON CONFLICT (version) DO NOTHING;
