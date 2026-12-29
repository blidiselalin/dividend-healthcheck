# Storage & data layer (agent deep dive)

## Production architecture

| Layer | Technology | Notes |
|-------|------------|--------|
| App | Streamlit (`app.py`) | HTTPS via host Caddy → `127.0.0.1:8501` |
| Database | **PostgreSQL 16** (Docker) | `DATABASE_URL` — **source of truth** |
| Market library | `stock_documents` (JSONB) | Shared S&P data. The in-app price daemon defaults to every 30 minutes with PostgreSQL. |
| Persistence | `dividendscope-persistent-data` | Compose volume. The PostgreSQL cluster lives under `/data/postgres`. |
| Legacy import | `/data/users/`, `/data/vectordb/` | Optional archive inputs for a one-time migration |

**Do not** add runtime paths that write portfolio or market data to SQLite files or Chroma when `DATABASE_URL` is set.

## Data ownership

| Data | Tables / store | Scoped by |
|------|----------------|-----------|
| Users | `users`, `access_requests` | global |
| Holdings | `holdings` | `user_id` |
| Trade fills and opening lots | `purchase_journal` | `user_id` |
| Deposits and month-end portfolio values | `monthly_deposits` | `user_id` |
| Monthly dividend totals | `net_dividends` | `user_id` |
| Cash receipts and computed payment history | `dividend_receipts` | `user_id` + symbol |
| IBKR accruals and statement coverage | `ibkr_dividend_accruals` | `user_id` + broker account |
| Sector targets | `users.settings` JSONB under `sector_targets` ([migration 016](../../../migrations/016_user_sector_targets.sql)) | `users.id` |
| Saved Growth lists | `growth_screen_snapshots` ([migration 014](../../../migrations/014_growth_screen_snapshots.sql)) | `user_id` + run ID |
| Market docs | `stock_documents` | symbol (shared) |
| Price history | `stock_price_history` | symbol (shared) |
| Dividend history | `stock_dividend_history` | symbol (shared) |
| Benchmark prices and metadata | `benchmark_price_history`, `benchmark_etf_info` | benchmark symbol (shared) |
| S&P 500 constituent snapshots | `sp500_constituent_snapshots` ([migration 017](../../../migrations/017_sp500_constituent_snapshots.sql)) | snapshot ID and capture timestamp (shared) |

Cash totals use the posted-receipt filters to exclude computed rows. Migration 018 keeps IBKR accruals and their statement cutoff in a separate account-scoped table. Portfolio resets and import rollback include schedules, and schedule updates participate in the portfolio fingerprint. Stock time series can be backfilled from document JSONB into the normalized history tables.

When sign-in updates an existing account ID, PostgreSQL cascades the change to its portfolio, broker schedules, and saved Growth lists in the same transaction. Sector targets remain on the updated `users` row. [Account ID migration](../../../migrations/019_cascade_portfolio_user_id_updates.sql).

New IBKR imports use database transactions for rollback. The legacy recovery reader still accepts SQLite recovery files from older imports. PostgreSQL reads its committed rows as the source of truth. [Import service](../../../services/portfolio_broker_import_service.py), [SQLite recovery reader](../../../services/portfolio_clear_service.py).

Growth screen runs can record complete S&P 500 membership captures in the shared history store. Saving a named list after model review writes the user-scoped run report through `GrowthScreenSnapshotStore`. [Growth list store](../../../services/research_screen.py), [membership snapshot store](../../../db/postgres_market_history_store.py).

## Required patterns

### Portfolio stores share one path

```python
from services.portfolio_context import create_portfolio_context

ctx = create_portfolio_context()
ctx.portfolio.list_holdings()
ctx.journal.list_purchases()
```

Never construct `PortfolioStore()` and `PurchaseJournalStore()` separately unless they share an explicit `db_path`.

### Postgres date columns

```python
from db.parsing import parse_date, parse_optional_date
```

Never `date.fromisoformat(row["column"])` on DB rows.

### Schema changes

1. Add `migrations/00N_description.sql` (incrementing).
2. `ensure_schema()` applies pending files via `schema_migrations`.
3. Mirror SQLite `CREATE TABLE` in store `_ensure_schema()` for local dev/tests only.
4. Run `python -m db --migrate` on deploy.

### Market library access

- Read: `services.shared_market_db.get_document(symbol)`
- Enrich: `data_ingestion.stock_enricher.create_stock_enricher()`

### Holdings count

- **Runtime (Postgres):** `db.connection.holding_count_for_user()`
- **Tests (SQLite file):** `utils.portfolio_db.sqlite_holding_count(path)`
- `holding_count(db_path)` routes to Postgres when cloud SQL is active and path is the current user's file

### sqlite3.Row fingerprinting

When hashing DB rows, iterate **column names** — not the row itself:

```python
tuple(row[key] for key in row.keys())  # not: for key in row
```

## Agent discipline

- Extend `create_portfolio_context()` and existing stores — do not add a second portfolio access layer.
- Schema changes need **one** migration file + mirror in store `_ensure_schema()` — not ad-hoc DDL in services.
- Grep before adding new store tables or JSON files under `/data/users/`.
