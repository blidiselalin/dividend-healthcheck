# Shared market library

Read company data through `services.shared_market_db`. Market refresh, enrichment, and backfill jobs use `data_ingestion.stock_enricher.create_stock_enricher()`. The shared library holds `stock_documents` and normalized price and dividend history. Reads assemble the document and available history for the ticker.

## Dividend dates and forecasts

`services.dividend_payment_dates` enriches payment dates from market records. Massive and Alpha Vantage are optional US calendar feeds configured with `MASSIVE_API_KEY` and `ALPHA_VANTAGE_API_KEY`. The adapters cache results and limit requests. Explicit **Sync dividends** can fetch configured sources. Portfolio views read saved data and available cached dates.

`services.portfolio_dividend_calendar` builds open-holding payment schedules and market projections. The calendar reconciliation matches broker events to avoid counting the same payment twice. [Portfolio cash views](portfolio-ui.md#analysis-views)

## Maintenance

| Task | Command |
| --- | --- |
| Populate or enrich the library | `python ingest_data.py --ensure-sp500 --enrich-existing` |
| Backfill thin price or dividend history | `python ingest_data.py --backfill-history --backfill-limit 120` |
| Fill normalized history from document data | `python ingest_data.py --sync-history-tables` |
| Import an archived market library | `./scripts/update_cloud_docker.sh --no-pull --migrate-files` |

PostgreSQL deployments run shared price refresh and thin-history jobs by default. Configure the intervals in [`.env.example`](../../../.env.example). The container applies migrations at startup and can import archived Chroma data and sync pending history. [Storage ownership](storage.md)
