# DividendScope v0.1.0-alpha.1 — scope and readiness

**Status:** Draft alpha candidate; not tagged, published, or deployed. Local feature tests pass, but the hosted alpha is **not ready** until the release gates below are closed or explicitly accepted by the owner.

**Audience:** Public visitors may use the fictitious session-only demo. Saving real portfolios is invite-only and requires configured Google sign-in. This alpha is for controlled feedback, not unrestricted registration.

## User-visible feature inventory

| Area exposed in the app | Implemented behavior | Limits and evidence |
|---|---|---|
| Product, Demo, and sign-in | Public product/demo routes; fictitious session portfolio; Google sign-in, invite/approval flow, admin controls, session clearing | Local routing/auth/isolation tests pass. Hosted OAuth, HTTPS proxy, cookies, and browser/mobile flows are unverified. |
| Portfolio Home and Holdings | Portfolio value/income summary, compact risk/sector health, stale/incomplete notices, all holdings, richer filters, full holding detail and source evidence | The complete one-page redesign and inline holding analysis on Home are deferred; existing detail/workspace routes remain available. |
| Manage portfolio | Manual holdings, purchase journal, deposits, background refresh, preview/apply for supported IBKR Activity Statement files | No live IBKR account connection, credential storage, orders, or rebalancing. Import recovery and rollback have local regression tests. |
| Dividend income | Posted non-excluded broker receipts count as received cash. Market-history cash is estimated when posted receipts are absent; duplicate payment events are deduplicated. Legacy rows with unknown provenance remain identified separately. | Estimated net uses the displayed 10% withholding assumption, not a tax calculation. Completeness depends on imported receipts and available history. The personal month-by-month Yahoo/broker reconciliation has not been verified in this checkout. |
| Calendar and growth | Payment calendar, projected/upcoming cash, dividend-growth and yield-history views | Forecasts are estimates and depend on source coverage; past market-history dates do not become confirmed receipts. |
| Sector Exposure | Eleven-sector market-value allocation, user-specific optional targets, concentration notices, Missing/Underweight/Balanced distinctions, and Add / Review / Wait cards | Holdings and target weights stay local. Candidates come from validated Growth Screen results; there is no public REST API or automatic trade size. |
| Growth Screen | New / Existing / Combined scope; one stock per model call; up to 40 reviews and top ten ranked results; structured reasons/risks; unchanged 55-column CSV; progress/errors | It scores a recent loaded-market-library shortlist, not all US stocks or all S&P 500 constituents. The prompt uses supplied evidence only; quote time, reporting periods, peer/fair-value evidence and live model judgment are not verified. Unsupported forward-upside and portfolio-diversification scores remain zero, so the current maximum score is 85. |
| S&P 500 membership/history | Per-run full membership snapshot when a fresh source or complete cache is available; latest 20 PostgreSQL snapshots and full-list CSV; background checks for 252 distinct price dates and four dividend records for current payers | Membership capture is separate from model scoring. Without PostgreSQL, only the current session snapshot remains. No live 500-symbol provider backfill was exercised. |
| Reports and assistant | Existing research exports/PDF where evidence is available; local FAQ/session answers and optional server-side Hugging Face conversation | Optional provider/model availability and external processing are not guaranteed; do not enter private broker/account details in assistant messages. |

## Alpha boundary

DividendScope is educational monitoring and research. It does not trade, calculate an order size, rebalance, connect to IBKR accounts, optimize taxes, or guarantee source completeness, model accuracy, market-data freshness, or uptime. Demo values never transfer automatically. An explicit guest try-list transfer carries only tickers, shares, and cost basis into an empty account portfolio; sample receipts and estimates are excluded.

Actual and estimated dividend cash are separate. Posted receipt rows are the received-cash evidence; library history is an estimate and may use shares on each ex-date. Historical totals whose source was not retained are labeled source-unknown. A displayed total can still be incomplete if statements or market history are missing.

## Current verification evidence — 20 November 2026

| Check | Result |
|---|---|
| Non-integration suite | 1,022 passed, 9 skipped, 18 integration tests deselected on Python 3.12 |
| Growth Screen test module | 67 passed, including prompt, packet, score/rank and output-contract checks |
| Pre-commit | ruff, ruff-format, mypy, and vulture passed across all files |
| PostgreSQL integration | Disposable PostgreSQL 16 migrations succeeded; 13 passed and 5 populated-library accuracy checks skipped on Python 3.12. Container and temporary data were removed. |
| Release image | Final source built with `0.1.0-alpha.1`; public badge regression, image label, secret exclusion, default entrypoint migrations against disposable PostgreSQL, and Streamlit health passed. Temporary artifacts were removed. |
| Startup safeguards | Compose parsed; DB password has no fixed fallback, test-user mode defaults off, and SEC requests require a configured identifying contact. |
| Data/model/provider services | No live S&P fetch, 500-ticker history backfill, live model assessment, or market-data accuracy run was made |
| Hosted release | OAuth/proxy/browser, backup/restore and deployed-provider behavior remain open |

These results apply to the local worktree only. The source checkout is detached and dirty; the temporary validation image was removed, and no clean-commit release image or alpha tag exists yet.

## Release gates

- [ ] Replace owner, legal, contact, hosting and license placeholders; complete privacy/terms review for the alpha operator.
- [ ] Exercise Google login, invite approval/denial, logout, access isolation and protected file import on the intended HTTPS host.
- [ ] Repeat the successful disposable PostgreSQL migration/integration checks against the clean-commit release image and capture startup/health evidence. The temporary local validation image passed this path.
- [ ] Demonstrate backup and restore in an isolated environment.
- [ ] Verify the configured market/model providers, rate limits, external-processing disclosures and structured-output behavior with intended accounts.
- [ ] Review dividend amounts against dated broker receipts and shares held on each ex-date; reconcile the reported personal monthly comparison from source records.
- [ ] Run accuracy checks against a populated, dated market library, including the full S&P membership/history workflow.
- [ ] Resolve or accept dependency findings for the exact release image; build and tag from a reviewed clean commit.

**Readiness decision:** Go for continued local alpha testing. No-go for an externally hosted alpha until the operator gates above are resolved or explicitly accepted. The app is not certified bug-free.

See [README](../../README.md), [draft alpha release notes](v0.1.0-alpha.1.md), [privacy](../../PRIVACY.md), [terms](../../TERMS.md), [security](../../SECURITY.md), and [support](../../SUPPORT.md).
