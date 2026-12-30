CREATE TABLE IF NOT EXISTS cursor_alert_credentials (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    encrypted_key TEXT NOT NULL
);
