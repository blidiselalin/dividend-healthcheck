# DividendScope

A local dashboard for portfolio value, dividend income, and investment research. The alpha is for educational use. [Release scope](docs/releases/ALPHA_SCOPE.md)

## Start locally

Install Docker with Compose v2, then run this from the repository root.

```bash
./scripts/deploy_from_local.sh --local
```

[Open DividendScope](http://localhost:8501). Run the same command after code changes. The launcher can start Docker Desktop and checks PostgreSQL, migrations, and app health. A fresh checkout uses a single-user workspace on localhost. Existing `.env` settings are reused.

| Action | Command |
| --- | --- |
| Check status | `docker compose ps` |
| Follow app logs | `docker compose logs -f dividendscope` |
| Stop the app and database | `docker compose stop` |
| Populate the shared stock library | `./scripts/deploy_from_local.sh --local --ingest` |

PostgreSQL uses the `dividendscope-persistent-data` volume. Updates leave a database backup in `~/dividendscope-backups`. `docker compose down -v` deletes the data volume.

## Using the portfolio

- **Home** leads with value, unrealized P/L, dividends this month, and estimated annual dividends. Six shortcut buttons open the workspace sections.
- **Manage portfolio → Import IBKR** accepts an Activity Statement CSV. You can also add holdings manually.
- **Holdings** opens position detail and allocation. Funds have their own group, and stocks without recorded dividends keep their equity sectors.
- **Dividend income**, **Dividend growth**, **Purchase journal**, and **Deposits & benchmarks** cover payments, payout trends, trades, and performance. **Growth screen** runs a library pre-screen and supports optional model review.

For local or hosted configuration, see [the environment example](.env.example). For hosted Google sign-in, HTTPS, and remote updates, use [the deployment guide](DEPLOY-GCP.md).

## Architecture

Streamlit runs the UI and background workers. PostgreSQL 16 stores user portfolios and the shared market library. The container applies migrations before Streamlit starts. [Storage details](.cursor/docs/agents/storage.md) · [Portfolio UI and jobs](.cursor/docs/agents/portfolio-ui.md)

### Project structure

| Path | Role |
| --- | --- |
| `app.py`, `ui/` | Streamlit entry point and workspace |
| `services/`, `data_ingestion/` | Portfolio workflows and market data |
| `db/`, `migrations/` | Storage and schema |
| `scripts/`, `docker-compose.yml` | Start, update, and maintain the stack |

## Development

Use Python 3.11 or 3.12. Direct Streamlit runs can use local development storage. Compose gives you the PostgreSQL setup.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
pre-commit run --all-files
pytest -m "not integration"
```

For integration tests, point `DATABASE_URL` at a disposable PostgreSQL database, run `python -m db --migrate`, then `pytest -m integration`. [Contributor guide](CONTRIBUTING.md) · [Agent guide](AGENTS.md)

[License](LICENSE) · [Security](SECURITY.md) · [Privacy](PRIVACY.md) · [Terms](TERMS.md) · [Support](SUPPORT.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Changelog](CHANGELOG.md)
