# DividendScope

A portfolio dashboard for holdings, dividends, and stock research. The alpha is for educational use. [Release scope](docs/releases/ALPHA_SCOPE.md)

## Start locally

Install Docker with Compose v2 and run this from the repository root.

```bash
./scripts/deploy_from_local.sh --local
```

[Open DividendScope](http://localhost:8501). Run the same command to update. A fresh local setup opens a single-user workspace. Updates back up PostgreSQL to `~/dividendscope-backups` and verify migrations and app health.

Add `--ingest` to populate the shared market library. Use `docker compose stop` to stop the stack and retain its data. See [configuration](.env.example) and [hosted deployment](DEPLOY-GCP.md).

## Using the portfolio

- **Home** shows position value, unrealized P/L, price coverage, dividend cash, and priority alerts. Search or filter positions to open a holding for details.
- **Manage portfolio → Import IBKR** accepts an Activity Statement CSV. The same panel supports manual holdings and purchases.
- **Dividend income** offers **Calendar & forecast** for open holdings and **Posted cash** for imported receipts, including sold positions. Calendar totals label posted cash, pending IBKR accruals, and market estimates separately.
- **Dividend growth** opens **Portfolio growth**. **Payout growth** compares regular per-share dividends across comparable completed years. **Business growth** shows stored sales, earnings, cash flow, and valuation for open positions.
- **Holdings**, **Purchase journal**, and **Deposits & benchmarks** cover allocation, trades, and recorded performance. **Growth screen** researches S&P 500 candidates with optional model review and saved lists.

### Alerts and optional news review

**Needs attention** groups Critical and High alerts by holding, with links to the underlying evidence. Dividend coverage, payout cuts, sustained yield pressure, company fundamentals, and material price drops contribute when supported by the data. **Load yield history** uses saved market data.

Set `DIVIDENDSCOPE_ALERTS_ENCRYPTION_KEY` as shown in [`.env.example`](.env.example) and restart the app to enable encrypted key storage. In **Admin console → Overview → Portfolio news agent**, save a named Cursor API key with agent access. The panel shows its saved name and key ID.

**Run Grok AI scan (paid)** requires confirmation and sends holding tickers and public evidence to Cursor. Current alerts link dated articles. [Cursor pricing](https://cursor.com/terms/pricing) · [Privacy](PRIVACY.md)

## Architecture

Streamlit renders saved portfolio and market data. Import, enrichment, and optional research jobs run in the background and apply results on the UI thread. PostgreSQL 16 keeps per-user portfolio records separate from the shared market library. The container applies migrations before Streamlit starts.

### Project structure

| Path | Role |
| --- | --- |
| `app.py`, `ui/` | Streamlit entry point and workspace |
| `services/`, `data_ingestion/` | Portfolio workflows and market data |
| `db/`, `migrations/` | Storage and schema |
| `scripts/`, `docker-compose.yml` | Start, update, and maintain the stack |

[Architecture rules](.cursor/rules/architecture.mdc) · [Storage ownership](.cursor/docs/agents/storage.md) · [Portfolio workflows](.cursor/docs/agents/portfolio-ui.md) · [Market library](.cursor/docs/agents/market-library.md)

## Development

Use Python 3.11 or 3.12. See [contributor setup](CONTRIBUTING.md) and the [agent guide](AGENTS.md).

```bash
pre-commit run --all-files
pytest -m "not integration"
```

For integration tests, point `DATABASE_URL` at a disposable PostgreSQL database. Run `python -m db --migrate` and `pytest -m integration`.

[License](LICENSE) · [Security](SECURITY.md) · [Privacy](PRIVACY.md) · [Terms](TERMS.md) · [Support](SUPPORT.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Changelog](CHANGELOG.md)
