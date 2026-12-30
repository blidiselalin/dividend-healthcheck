ALTER TABLE cursor_alert_credentials
    ADD COLUMN IF NOT EXISTS key_name TEXT NOT NULL DEFAULT 'Portfolio news agent',
    ADD COLUMN IF NOT EXISTS key_identifier TEXT NOT NULL DEFAULT gen_random_uuid()::text;
