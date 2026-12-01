# Alpha release validation and follow-up

This file distinguishes the published alpha tag from the follow-up changes on the current branch. It does not change or retag the published release.

## Published baseline

- Release: [`v0.1.0-alpha.1`](https://github.com/blidiselalin/dividend-healthcheck/releases/tag/v0.1.0-alpha.1)
- Tag commit: `79a3bf879f1a2850259d73edf5bae116d21d5eb5`
- Release type: local prerelease; no attached build assets

## Alpha.1 deployment limitation

The published tag excludes `.streamlit/secrets.toml` from the Docker build and does not mount it at runtime. With the documented Compose deployment, OAuth may therefore remain unconfigured and the app can skip the login gate. Do not use alpha.1 Compose for real-portfolio access on a public host. The fail-closed changes below are unreleased until a new commit and tag.

## Follow-up changes after alpha.1

Commit `4f3dcce` contains the Compose OAuth configuration and the deterministic yield-history fixture. The working tree for the November 24 audit extends that baseline with the following changes.

- The app keeps the portfolio closed when mandatory OAuth secrets are missing or incomplete. The public Research demo reads from the shared library and uses its sample snapshot when a document is unavailable.
- PostgreSQL stores portfolio values in user-scoped tables. The shared market library filters those fields on read and write. Migration `013_remove_shared_portfolio_fields` removes older copies from the shared JSON documents.
- The import test exercises two separate PostgreSQL users and compares what each user can read after both broker imports. AppTest covers the real authentication entry point and the offline Research demo.
- CI reports Python line and branch coverage for the unit and PostgreSQL integration jobs.

## Integration and coverage audit, November 24, 2026

| Check | Local result |
| --- | --- |
| Unit tests on Python 3.11 and 3.12 | 905 passed and 9 skipped on each version |
| PostgreSQL 16 on Python 3.11 and 3.12 | 9 passed and 5 skipped on each version |
| Migration 013 | Applied on fresh databases and on a synthetic existing row. The shared record retained its market fields. |
| Pre-commit | Ruff, Ruff format, strict mypy and vulture passed |
| Python coverage with both suites on 3.12 | 56.39% of executable statements and 42.78% of branches across 190 files |

The baseline at `4f3dcce` measured 56.25% of statements and 42.73% of branches. The new run reached 28.84% of UI statements and 14.63% of its branches. Fourteen Python files with executable statements had no lines executed. Coverage counts Python statements and branches, so the result does not measure the coverage of shell scripts, SQL, deployment or OAuth with Google.

Comparing complete Python function bodies with at least 26 AST nodes, excluding docstrings and source positions, found seven exact duplicate groups before the change and one after it. Shared functions now handle public event deduplication, open positions, benchmark month ends, database timestamps, provider request timing and CLI progress. The remaining exact pair is initialization in `DividendIncomeStore` and `PurchaseJournalStore`, each of which runs its own schema and seed methods. This scan does not detect all partial or semantic duplication.

Five optional PostgreSQL checks require a populated market library. The OAuth tests use the local application entry point, and the PostgreSQL test binds two separate user IDs. Live Google sign-in and staging still need separate verification.

## Portfolio workspace coverage, November 25, 2026

Six new AppTest scenarios use the app entry point or the Growth Screen panel with isolated data. They cover holdings search and navigation, broker cash versus estimates, the purchase journal, saving deposits, switching holdings during a news outage, and submitting the real Growth Screen prompt through a simulated provider.

The tests exposed gaps in navigation and provider error handling. Search now treats punctuation as literal text, holding headings follow the selected ticker, and unavailable Yahoo news leaves the rest of the holding page usable. Empty portfolios retain their navigation and can open Growth Screen, which keeps the last valid table visible when a provider request fails.

| Python coverage, unit and PostgreSQL tests combined | November 24 | November 25 |
| --- | ---: | ---: |
| All executable statements | 56.39% | 68.14% |
| All branches | 42.78% | 51.95% |
| UI statements | 28.84% | 65.38% |
| UI branches | 14.63% | 42.91% |

Each Python 3.11 and 3.12 run passed 911 unit tests and 9 PostgreSQL integration tests with zero failures. Nine unit tests and five market library data checks were skipped per version. All 13 migrations applied on fresh PostgreSQL databases. Pre-commit passed, including the new AppTest file. GitHub Actions for these changes and live Google sign-in remain open.

## Explicit alpha scope exclusions

- **Run-dated S&P 500 constituent snapshots with market history for every member:** not included in alpha.1. The existing current-universe/peer ingestion does not preserve a constituent snapshot for each run. Keep this as a planned integration item; do not describe it as working.
- **Yahoo month-by-month dividend reconciliation for the user's holdings:** not completed or verified for alpha.1. Automated tests cover actual/estimated dividend calculation paths, but a holdings table alone does not supply the dated receipt ledger needed to reconcile October and November totals. This remains a planned validation item requiring a dated export or transaction records.

## Release gate for the next alpha

- [x] Run the unit tests locally on Python 3.11 and 3.12.
- [ ] Verify the Python 3.11 and 3.12 jobs on GitHub for a commit containing the follow-up patch.
- [x] Pre-commit passed on the current checkout: Ruff, Ruff format, strict mypy, and vulture.
- [x] Verify missing and incomplete OAuth settings through the app entry point.
- [x] Run PostgreSQL integration tests for two isolated portfolios and verify migration 013.
- [ ] Exercise Google sign-in and two real sessions in staging.
- [ ] Run market data accuracy checks with an enriched shared library.
- [ ] Put exact test results and the scope exclusions above in the next alpha release notes.
- [ ] Publish a new alpha tag only after these gates pass. Do not move `v0.1.0-alpha.1`.
