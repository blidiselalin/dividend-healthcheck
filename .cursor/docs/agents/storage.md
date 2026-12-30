# Storage and ownership

PostgreSQL 16 is the production source of truth when `DATABASE_URL` is set. Compose stores the database in the `dividendscope-persistent-data` volume under `/data/postgres`. SQLite is used for local development and unit tests. Archived SQLite and Chroma data can be imported during migration. [Deployment and backups](../../../DEPLOY-GCP.md#data-and-operations)

| Data | PostgreSQL tables | Scope |
| --- | --- | --- |
| Accounts and access requests | `users`, `access_requests` | Application |
| Positions, trades, and deposits | `holdings`, `purchase_journal`, `monthly_deposits` | User |
| Posted and computed dividend records | `dividend_receipts` | User and ticker |
| Pending IBKR accruals and statement cutoff | `ibkr_dividend_accruals` | User and broker account |
| Saved monthly dividend totals | `net_dividends` | User |
| Sector targets and saved Growth Screen lists | `users.settings`, `growth_screen_snapshots` | User |
| Company data, price and dividend history | `stock_documents`, `stock_price_history`, `stock_dividend_history` | Shared by ticker |
| Benchmarks and dated S&P 500 membership | `benchmark_price_history`, `benchmark_etf_info`, `sp500_constituent_snapshots` | Shared |
| Portfolio news agent credential | `cursor_alert_credentials` | One encrypted application key with an admin-managed name and ID |

Posted cash queries use the posted-receipt filters. Import transactions, resets, and portfolio fingerprints include IBKR accruals. Account ID updates cascade to portfolio records and saved research lists. [IBKR accruals](../../../migrations/018_ibkr_dividend_accruals.sql) · [Account IDs](../../../migrations/019_cascade_portfolio_user_id_updates.sql)

The Cursor encryption secret comes from `DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY` in the server environment. Keep it separately from database backups. [Credential metadata](../../../migrations/021_cursor_alert_key_metadata.sql)

## Store conventions

- Use `services.portfolio_context.create_portfolio_context()` to share one database path and user scope for portfolio operations.
- Parse database dates with `db.parsing.parse_date` or `parse_optional_date`. For SQLite fingerprints, iterate row keys with `tuple(row[key] for key in row.keys())`.
- Add an ordered SQL migration and mirror the schema in the relevant SQLite store when local development uses that table. The entrypoint applies migrations via `python -m db --migrate`.
- Read company records via `services.shared_market_db`. [Market library](market-library.md)
- Use `db.connection.holding_count_for_user()` for PostgreSQL holding counts and `utils.portfolio_db.sqlite_holding_count()` for file-based tests.
