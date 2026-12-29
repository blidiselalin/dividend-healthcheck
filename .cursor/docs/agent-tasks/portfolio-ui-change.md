# Task: change portfolio UI behavior

1. Read `.cursor/docs/agents/portfolio-ui.md` and `.cursor/rules/ui-streamlit.mdc`.
2. **Search first** — grep `ui/` and `services/portfolio_*` for an existing pattern before adding files or helpers.
3. Identify whether the change is:
   - **Render-only** (display) — edit `ui/*` only; no new service module
   - **Data/session** — extend `services/portfolio_*` + minimal `ui/*` wiring
   - **DB write** — use `create_portfolio_context()`, then schedule refresh
4. After DB mutations, schedule reload — do **not** call `build_rows_with_cache` synchronously in render paths:
   ```python
   from services.portfolio_refresh import schedule_portfolio_reload
   schedule_portfolio_reload(live_prices=True)
   ```
5. For a completed **IBKR import**, use the existing `apply_ibkr_import_result()` handler. It records reconciliation feedback and queues `schedule_portfolio_reload(live_prices=False)`.
6. For tests that need updated session state, apply the completed background result.
7. If you replace UI behavior, remove dead code or unused session keys in the same change.
8. Verify:
   ```bash
   pytest -m "not integration" -q
   pre-commit run --all-files
   ```

## Streamlit reminders

- Never `with st:` — use `with st.sidebar:` or call widgets directly on the main page.
- Session keys shared across modules: prefer `ui/session_keys.py` to avoid circular imports.
