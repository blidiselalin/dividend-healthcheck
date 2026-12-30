# Portfolio workflows

## Sessions and background jobs

| Concern | Entry point |
| --- | --- |
| Restore the saved snapshot | `services.portfolio_ui_cache.hydrate_session_from_disk()` |
| Detect portfolio changes | `services.portfolio_session` checks the fingerprint in `utils/portfolio_db.py`. It covers holdings, journal, deposits, dividends, and IBKR accrual updates. |
| Queue a reload | `services.portfolio_refresh.schedule_portfolio_reload()` uses the library by default. **Refresh live prices** requests live quotes. |
| Apply results | `services.deferred_startup.apply_background_results()` applies completed jobs on the Streamlit thread. |
| Load yield history | Home calls `trigger_yield_preload(allow_library_backfill=False)` to use saved market history. |

Keep renders responsive by reading cached data while jobs run. Session enrichment is opt-in through **Background tasks**. Shared market refreshes have separate settings. Loaded views pick up those quotes through `schedule_scheduled_price_ui_sync_if_needed()`. [Market refresh settings](market-library.md)

## IBKR import

`ibkr_activity_parser` parses Activity Statements. `portfolio_broker_import_service` validates and writes merge or full-replace imports in a transaction. A failure preserves the previous committed portfolio. Broker fill identities support deduplication. Reconcile missing holdings only from a complete statement, and use `drop_holding()` to preserve trades and cash receipts for sold positions.

`schedule_ibkr_import()` starts the background job. `ui.portfolio_manage_panel.apply_ibkr_import_result()` publishes its result and queues a library reload. For CLI import, use [`scripts/import_ibkr_activity.py`](../../../scripts/import_ibkr_activity.py).

## Analysis views

| View | Source and behavior |
| --- | --- |
| Home | `ui.portfolio_home` and `ui.portfolio_summary` show open-position value, unrealized P/L, price coverage, monthly dividend cash, and annual estimates. The positions table uses the same Critical and High alerts as **Needs attention**. |
| Calendar & forecast | `portfolio_dividend_calendar` uses open holdings. Filters run in a Streamlit fragment. The next 12 months distinguish outstanding IBKR accruals and market projections. |
| Posted cash | `portfolio_dividend_cash` matches broker receipts with accruals and estimates, and `portfolio_dividend_income_service` prepares posted totals. Year-to-date cash by ticker includes sold positions. The page builds the selected calendar or cash view on demand. |
| Portfolio growth | `portfolio_dividend_growth_service` compares observed regular dividends across comparable completed years. `research_screen.owned_company_growth()` uses stored business metrics for open holdings, with report dates shown where available. |
| Growth screen | `research_screen` pre-screens S&P 500 candidates and supports optional model review and user-scoped saved lists. |

## Risk and news

`clear_dividend_risk` and `company_risk` assess payout coverage, cuts, sustained historical yield pressure, and company fundamentals. Recent adjusted-price declines are measured in `portfolio_news_alerts`. `ui.clear_dividend_risk_panel` puts Critical alerts first and orders High alerts by evidence date.

The paid review runs after confirmation via `schedule_portfolio_news_alerts()`. It sends tickers and public evidence to Cursor/Grok and keeps results in the session. Holding detail reuses recent reviewed articles. A news alert leaves Home when its cited evidence ages out of the seven-day window.

## Other entry points

- Deposits and benchmarks use `schedule_deposits_history()` for valuation and benchmark jobs. Charts read saved values. Dated FX history has a separate job.
- Onboarding lives in `services/portfolio_onboarding.py` and `ui/portfolio_onboarding.py`. Workspace labels live in `ui/theme.py`.
- The Assistant uses `ui/chatbot_widget.py` and `services/chatbot_service.py`. Inference runs on the server. Set `DIVIDENDSCOPE_CHATBOT_ENABLED=0` to hide it.
