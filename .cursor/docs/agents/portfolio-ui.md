# Portfolio UI session (agent deep dive)

Do **not** block Streamlit reruns with synchronous portfolio rebuilds in `ui/*`.

## Module map

| Concern | Module | Pattern |
|---------|--------|---------|
| DB changed since last load | `services/portfolio_session.py` | `compute_portfolio_db_fingerprint()` → `schedule_portfolio_refresh()` |
| Fast startup | `services/portfolio_ui_cache.py` | `hydrate_session_from_disk()` restores cached rows. With automatic tasks enabled, an empty cache can queue `warm_portfolio` and a stale cache can queue a reload. |
| User-triggered reload | `services/portfolio_refresh.py` | `schedule_portfolio_reload(live_prices=…)` |
| IBKR import completion | `ui/portfolio_manage_panel.py` | `apply_ibkr_import_result()` records issues and calls `schedule_portfolio_reload(live_prices=False)`. |
| Empty session, DB has holdings | `ui/portfolio_load_prompt.py` | “Load portfolio now” or Background tasks |
| Apply job results | `services/deferred_startup.py` | `apply_background_results()` on main thread only |

Do **not** add another reload helper or duplicate session-reset logic in `ui/*` — call the service above.

The fingerprint covers `holdings`, `purchase_journal`, `monthly_deposits`, `dividend_receipts`, `net_dividends`, and `ibkr_dividend_accruals` in `utils/portfolio_db.py`.

## Background tasks (opt-in)

Automatic enrichment is **off by default** (`services/background_task_prefs.py`). Users enable via sidebar **Background tasks** or the session checkbox.

| Manual control | Module |
|----------------|--------|
| Sidebar panel | `ui/background_tasks_panel.py` |
| Startup scheduling gate | `services/deferred_startup.schedule_startup_tasks()` |
| Price/history daemons | `services/price_refresh_scheduler.py` runs shared quote refreshes every 30 minutes and thin-history backfill every six hours by default when `DATABASE_URL` is set. |
| UI sync after price daemon | `schedule_scheduled_price_ui_sync_if_needed()` — rebuilds session from library; not gated on auto-background prefs |

## IBKR Activity Statement import

- Parser: `services/ibkr_activity_parser.py`
- Merge and full replace use `portfolio_transaction()` in `services/portfolio_broker_import_service.py`. A failed import rolls back, and concurrent PostgreSQL readers see the previously committed portfolio until the replacement commits.
- The **Import IBKR** tab calls `schedule_ibkr_import()` in `services/deferred_startup.py`. On completion, statement and reconciliation issues remain available in the import summary while the portfolio reload runs in the background. [Import panel](../../../ui/portfolio_manage_panel.py).
- CLI: `scripts/import_ibkr_activity.py`
- Migration 009 stores trade provenance and side. Migration 015 adds broker fill identities for deduplication. Migration 018 stores outstanding dividend accruals by account and statement period.
- Deposit activity and statement NAV/FX populate `monthly_deposits`. Timeline sync reports progress for the import job.
- Partial account migrations preserve holdings the statement cannot reconcile. For a complete snapshot, the optional reconciliation uses `drop_holding()` for missing broker positions. Journal lots and posted receipts remain available for historical views.

## Dividend and position views

- The Home snapshot shows open-position value and unrealized P/L. The journal's realized-sales summary uses reported IBKR P/L and labeled FIFO estimates, including losses. Posted net dividends remain available across imported dates.
- For completed months, `services/portfolio_dividend_cash.py` prioritizes posted broker receipts, outstanding IBKR accruals, then market-history estimates for uncovered periods. A matching posted receipt replaces its estimate. Previous-month calendar totals use the same reconciliation for the calendar's open-holding scope. Current and future estimates use open positions.
- `services/clear_dividend_risk.py` calculates dividend alerts and annual growth streaks. `ui/clear_dividend_risk_panel.py` groups and ranks history alerts in one row per open holding with dividend history and lists qualifying growers by streak length.

## Deposits and benchmarks

`schedule_deposits_history()` in `services/deferred_startup.py` queues valuation and benchmark work separately. The Streamlit fragment polls job progress and renders data already saved in `monthly_deposits` and the benchmark store. Portfolio backfill preserves existing month-end values. Benchmark refresh saves each symbol as it arrives, and the chart reads the store with `fetch_remote=False`. Dated FX history has its own job and retry action.

## New-user onboarding

- Steps: `services/portfolio_onboarding.py`
- UI: `ui/portfolio_onboarding.py`
- Align copy with background-job flow and `PORTFOLIO_NAV` section hints in `ui/theme.py`

## Chatbot

- UI: `ui/chatbot_widget.py` — sidebar Assistant expander
- Logic: `services/chatbot_service.py` — FAQ first, optional Hugging Face server-side
- Do **not** call inference APIs from `components.html` / browser JS
- Disable UI: `DIVIDENDSCOPE_CHATBOT_ENABLED=0`
- Tests: `tests/test_chatbot_service.py`

## UI change discipline

- Render-only changes stay in `ui/*` — do not add service wrappers for one `st.dataframe` call.
- Shared session key strings → `ui/session_keys.py` (constants only, no logic).
- Do not copy-paste reload/fingerprint logic into a panel — import from `services/portfolio_*`.
