"""
Sidebar UI to add tickers, edit holdings, log purchases/deposits, and refresh portfolio sections.
"""

from __future__ import annotations

from calendar import month_name
from datetime import date
from typing import Callable

import streamlit as st

from services.portfolio_management_service import PortfolioManagementService
from services.portfolio_refresh import schedule_portfolio_reload
from services.portfolio_session import is_demo_session, user_has_holdings_in_db
from ui.inline_operation_progress import inline_operation_progress


def _after_change(
    message: str,
    *,
    full_reload: bool = True,
    sections: list[str] | None = None,
) -> None:
    from services.portfolio_session import invalidate_holdings_cache

    invalidate_holdings_cache()
    if full_reload:
        schedule_portfolio_reload(live_prices=False, sections=sections or ["all"])
        st.success(f"{message} Updating views in the background.")
    else:
        from services.portfolio_refresh import invalidate_section_caches

        invalidate_section_caches(sections or ["journal", "deposits"])
        st.success(message)
    st.rerun()


def _month_label(year: int, month: int) -> str:
    return f"{month_name[int(month)]} {int(year)}"


def _render_monthly_evolution_tab(service: PortfolioManagementService) -> None:
    """Add or edit monthly snapshots in USD while retaining EUR storage."""
    from services.fx_rate_service import verified_eur_per_usd
    from services.portfolio_monthly_valuation import valuation_as_of

    st.caption(
        "Record monthly deposits and optional end-of-month portfolio values in USD. "
        "Existing EUR records are converted using a dated reference or broker-implied rate."
    )
    deposits = service.list_deposits()
    missing_portfolio = service.deposits_missing_portfolio_value()
    if missing_portfolio:
        labels = ", ".join(item.label for item in missing_portfolio[-6:])
        st.warning(f"Missing portfolio value: **{labels}**. Select a month to enter it.")
    period_labels = {"__new__": "Add new month…"}
    period_labels.update(
        {item.period_key: f"{item.label} ({item.period_key})" for item in deposits}
    )
    period_keys = ["__new__"] + [item.period_key for item in deposits]
    if missing_portfolio and st.session_state.get("pm_evo_period", "__new__") == "__new__":
        st.session_state["pm_evo_period"] = missing_portfolio[-1].period_key
    selected = st.selectbox(
        "Month", period_keys, format_func=lambda key: period_labels[key], key="pm_evo_period"
    )
    existing = next((item for item in deposits if item.period_key == selected), None)
    form_key = selected if existing else "new"
    year = st.number_input(
        "Year",
        min_value=2000,
        max_value=2100,
        value=existing.period.year if existing else date.today().year,
        key=f"pm_evo_year_{form_key}",
    )
    month = st.number_input(
        "Month",
        min_value=1,
        max_value=12,
        value=existing.period.month if existing else date.today().month,
        key=f"pm_evo_month_{form_key}",
    )
    st.text_input(
        "Label",
        value=existing.label if existing else _month_label(year, month),
        key=f"pm_evo_label_{form_key}",
    )
    fx = verified_eur_per_usd(valuation_as_of(date(year, month, 1)), deposits)
    default_usd = float(existing.deposit_usd) if existing else 0.0
    if existing and default_usd <= 0 and existing.deposit_eur > 0 and fx:
        default_usd = existing.deposit_eur / fx
    default_port = (
        existing.portfolio_eur / fx if existing and existing.portfolio_eur > 0 and fx else 0.0
    )
    if fx is None:
        st.warning(
            "No dated EUR/USD rate is available for this month. Saving is disabled to protect existing records."
        )
    else:
        st.caption(f"Storage conversion: 1 USD = {fx:.4f} EUR for the selected month.")
    rows = st.session_state.get("portfolio_details_rows") or []
    total_usd = sum(getattr(row, "current_value", 0) or 0.0 for row in rows)
    if total_usd > 0 and st.button(
        f"Use live portfolio (${total_usd:,.0f})", key=f"pm_evo_live_{form_key}"
    ):
        st.session_state[f"pm_evo_port_usd_{form_key}"] = total_usd
        st.rerun()
    st.number_input(
        "Deposit USD", min_value=0.0, value=default_usd, step=1.0, key=f"pm_evo_usd_{form_key}"
    )
    st.number_input(
        "Portfolio USD (end of month)",
        min_value=0.0,
        value=default_port,
        step=1.0,
        key=f"pm_evo_port_usd_{form_key}",
        help="Used for monthly evolution when a journal valuation is unavailable.",
    )
    if st.button("Save month", key=f"pm_evo_save_{form_key}", disabled=fx is None):
        try:
            assert fx is not None
            year_val = int(st.session_state[f"pm_evo_year_{form_key}"])
            month_val = int(st.session_state[f"pm_evo_month_{form_key}"])
            label = st.session_state[f"pm_evo_label_{form_key}"].strip() or _month_label(
                year_val, month_val
            )
            deposit_usd = float(st.session_state[f"pm_evo_usd_{form_key}"])
            portfolio_usd = float(st.session_state[f"pm_evo_port_usd_{form_key}"])
            same_period = (
                existing is not None
                and existing.period.year == year_val
                and existing.period.month == month_val
            )
            deposit_eur = (
                existing.deposit_eur
                if same_period and abs(deposit_usd - default_usd) < 0.005
                else round(deposit_usd * fx, 2)
            )
            portfolio_eur = (
                existing.portfolio_eur
                if same_period and abs(portfolio_usd - default_port) < 0.005
                else round(portfolio_usd * fx, 2)
            )
            with inline_operation_progress("Saving monthly snapshot") as progress:
                progress("Writing deposit and portfolio values…", 0.35)
                saved = service.add_deposit(
                    year=year_val,
                    month=month_val,
                    label=label,
                    deposit_eur=deposit_eur,
                    deposit_usd=deposit_usd,
                    portfolio_eur=portfolio_eur,
                )
                progress("Updating dashboard caches…", 0.85)
            msg = f"Saved {saved.label}."
            if saved.portfolio_eur <= 0:
                msg += " Portfolio value is still zero — evolution charts will skip this month."
            _after_change(msg, full_reload=False, sections=["deposits", "dashboard"])
        except Exception as exc:
            st.error(str(exc))


def render_portfolio_manage_sidebar() -> None:
    """Portfolio management expander in the sidebar."""
    from services.deferred_startup import JOB_IBKR_IMPORT, _job_running

    if _job_running(JOB_IBKR_IMPORT):
        with st.sidebar.expander("Manage portfolio", expanded=True):
            st.info(
                "Import in progress. Holdings show the previous snapshot; other data may update during import. Portfolio editing will resume when it finishes."
            )
        return
    service = PortfolioManagementService()

    show_manage_tip = bool(st.session_state.pop("portfolio_onboarding_show_manage_tip", False))
    focus_import = bool(st.session_state.pop("portfolio_manage_focus_import", False))
    expand_manage = (
        is_demo_session()
        or not user_has_holdings_in_db()
        or bool(st.session_state.pop("portfolio_manage_expand", False))
        or show_manage_tip
        or focus_import
    )
    with st.sidebar.expander("Manage portfolio", expanded=expand_manage):
        if focus_import:
            st.info(
                "Use the **Import IBKR** tab to upload an Activity Statement CSV "
                "(trades, dividends, deposits, and positions when available)."
            )
        elif show_manage_tip and not user_has_holdings_in_db():
            st.info(
                "**Step 1:** Add a ticker below, or open **Import IBKR** for a broker "
                "statement. Views refresh in the background automatically."
            )
        elif show_manage_tip:
            st.info(
                "Tips: **Add ticker**, **Purchase**, **Import IBKR**, or "
                "**Monthly evolution**. Changes refresh Home in the background."
            )

        # Streamlit always opens the first tab — put Import first when guided here.
        if focus_import:
            tab_ibkr, tab_add, tab_edit, tab_buy, tab_evolution = st.tabs(
                ["Import IBKR", "Add ticker", "Edit position", "Purchase", "Monthly evolution"]
            )
        else:
            tab_add, tab_edit, tab_buy, tab_evolution, tab_ibkr = st.tabs(
                ["Add ticker", "Edit position", "Purchase", "Monthly evolution", "Import IBKR"]
            )

        with tab_add:
            st.caption(
                "Adds a holding to your portfolio and fetches market data into the shared library."
            )
            st.text_input("Ticker", key="pm_add_symbol", placeholder="e.g. VZ")
            st.number_input("Shares", min_value=0.0, value=10.0, step=1.0, key="pm_add_shares")
            st.number_input(
                "Avg cost / share (USD)",
                min_value=0.0,
                value=0.0,
                step=0.01,
                key="pm_add_avg",
            )
            st.number_input(
                "Commission (USD)",
                min_value=0.0,
                value=0.0,
                step=0.01,
                key="pm_add_comm",
            )
            st.text_input(
                "Company name (optional)",
                key="pm_add_company",
                help="Filled from Yahoo Finance if left blank.",
            )
            st.checkbox("Skip Yahoo validation", key="pm_add_skip")
            if st.button("Add to portfolio", type="primary", key="pm_add_btn"):
                try:
                    symbol = str(st.session_state.get("pm_add_symbol") or "").strip()
                    if not symbol:
                        st.error("Enter a ticker symbol.")
                    elif st.session_state.pm_add_shares <= 0:
                        st.error("Shares must be greater than zero.")
                    elif st.session_state.pm_add_avg <= 0 and not st.session_state.pm_add_skip:
                        st.error("Enter average cost per share.")
                    else:
                        with inline_operation_progress(f"Adding {symbol.upper()}") as progress:
                            progress("Validating symbol and saving holding…", 0.25)
                            result = service.add_ticker(
                                symbol,
                                shares=st.session_state.pm_add_shares,
                                avg_cost_per_share=st.session_state.pm_add_avg or 0.01,
                                commission=st.session_state.pm_add_comm,
                                company_name=(st.session_state.pm_add_company.strip() or None),
                                skip_validation=st.session_state.pm_add_skip,
                            )
                            progress("Syncing market library…", 0.85)
                        sync = result.get("vector_sync") or {}
                        created = sync.get("created", 0)
                        msg = f"Added {result['symbol']}."
                        if created:
                            msg += " New analysed stocks document created."
                        _after_change(msg)
                except ValueError as exc:
                    st.error(str(exc))
                except Exception as exc:
                    st.error(f"Could not add ticker: {exc}")

        holdings = service.list_holdings()
        symbols = [h.symbol for h in holdings]

        with tab_edit:
            if not symbols:
                st.info("No holdings yet. Add a ticker first.")
            else:
                pick = st.selectbox("Position", symbols, key="pm_edit_symbol")
                current = next(h for h in holdings if h.symbol == pick)
                previous_pick = st.session_state.get("pm_edit_symbol_prev")
                if previous_pick != pick:
                    st.session_state["pm_edit_shares"] = float(current.shares)
                    st.session_state["pm_edit_avg"] = float(current.avg_cost_per_share)
                    st.session_state["pm_edit_comm"] = float(current.commission)
                    st.session_state["pm_edit_company"] = current.company_name or ""
                    st.session_state["pm_edit_symbol_prev"] = pick
                new_shares = st.number_input(
                    "Shares",
                    min_value=0.0,
                    value=float(st.session_state.get("pm_edit_shares", current.shares)),
                    step=1.0,
                    key="pm_edit_shares",
                )
                new_avg = st.number_input(
                    "Avg cost / share",
                    min_value=0.0,
                    value=float(st.session_state.get("pm_edit_avg", current.avg_cost_per_share)),
                    step=0.01,
                    key="pm_edit_avg",
                )
                new_comm = st.number_input(
                    "Commission",
                    min_value=0.0,
                    value=float(st.session_state.get("pm_edit_comm", current.commission)),
                    step=0.01,
                    key="pm_edit_comm",
                )
                st.caption(
                    f"Dividends received (auto): **${current.dividends_paid:,.2f}** — "
                    "updated from market history when you reload portfolio data."
                )
                new_company = st.text_input(
                    "Company name",
                    value=st.session_state.get("pm_edit_company", current.company_name or ""),
                    key="pm_edit_company",
                )
                col_save, col_del = st.columns(2)
                with col_save:
                    if st.button("Save changes", key="pm_edit_save"):
                        if new_shares <= 0:
                            st.error("Shares must be greater than zero.")
                        elif new_avg <= 0:
                            st.error("Average cost per share must be greater than zero.")
                        else:
                            try:
                                with inline_operation_progress(f"Updating {pick}") as progress:
                                    progress("Saving position changes…", 0.4)
                                    service.update_holding_fields(
                                        pick,
                                        shares=new_shares,
                                        avg_cost_per_share=new_avg,
                                        commission=new_comm,
                                        company_name=new_company.strip() or None,
                                    )
                                    progress("Refreshing portfolio views…", 0.85)
                                _after_change(f"Updated {pick}.")
                            except Exception as exc:
                                st.error(str(exc))
                with col_del:
                    if st.button("Remove", key="pm_edit_remove"):
                        try:
                            with inline_operation_progress(f"Removing {pick}") as progress:
                                progress("Removing holding…", 0.4)
                                removed = service.remove_ticker(pick)
                                progress("Refreshing portfolio views…", 0.85)
                            if removed:
                                _after_change(f"Removed {pick}.")
                            else:
                                st.error("Could not remove position.")
                        except Exception as exc:
                            st.error(str(exc))

        with tab_evolution:
            _render_monthly_evolution_tab(service)

        with tab_buy:
            if not symbols:
                st.info("Add a holding before logging purchases.")
            else:
                st.caption(
                    "Log a buy with share count and commission. "
                    "Your position totals update automatically."
                )
                st.selectbox("Ticker", symbols, key="pm_buy_symbol")
                st.date_input("Purchase date", value=date.today(), key="pm_buy_date")
                st.number_input(
                    "Shares",
                    min_value=0.0,
                    value=0.0,
                    step=1.0,
                    key="pm_buy_shares",
                )
                st.number_input(
                    "Price per share (USD)",
                    min_value=0.0,
                    value=0.0,
                    step=0.01,
                    key="pm_buy_price",
                )
                st.number_input(
                    "Commission (USD)",
                    min_value=0.0,
                    value=0.0,
                    step=0.01,
                    key="pm_buy_commission",
                    help="Broker fee for this purchase, separate from the share price.",
                )
                if st.button("Log purchase", key="pm_buy_btn"):
                    try:
                        shares = float(st.session_state.pm_buy_shares)
                        price = float(st.session_state.pm_buy_price)
                        commission = float(st.session_state.pm_buy_commission)
                        if shares <= 0:
                            st.error("Shares must be greater than zero.")
                        elif price <= 0:
                            st.error("Price per share must be greater than zero.")
                        else:
                            symbol = st.session_state.pm_buy_symbol
                            with inline_operation_progress(
                                f"Logging purchase for {symbol}"
                            ) as progress:
                                progress("Recording purchase in journal…", 0.35)
                                service.add_purchase(
                                    symbol,
                                    st.session_state.pm_buy_date,
                                    price,
                                    shares=shares,
                                    commission_usd=commission,
                                )
                                progress("Updating position totals…", 0.85)
                            _after_change(
                                f"Logged purchase for {symbol} ({shares:g} shares).",
                                full_reload=True,
                            )
                    except ValueError as exc:
                        st.error(str(exc))
                    except Exception as exc:
                        st.error(str(exc))

        with tab_ibkr:
            _render_ibkr_import_tab()


def _mask_broker_account(account: str | None) -> str:
    text = (account or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "••••"
    return f"••••{text[-4:]}"


def _render_ibkr_import_tab() -> None:
    """Upload IBKR Activity Statement CSV and merge or replace portfolio data."""
    from services.background_jobs import has_active_jobs
    from services.deferred_startup import schedule_ibkr_import
    from services.guidance_analytics import track_guidance_event
    from services.ibkr_activity_parser import ImportIssueLevel
    from services.portfolio_broker_import_service import ImportMode, preview_import
    from services.portfolio_import_pipeline import content_fingerprint
    from services.portfolio_onboarding import LAST_IMPORT_SUMMARY_KEY
    from ui.user_guidance import (
        render_import_capabilities_caption,
        render_import_result_guidance,
    )

    if is_demo_session():
        st.info("IBKR import is disabled for the demo account.")
        return

    st.caption(
        "Import an **Interactive Brokers Activity Statement** CSV (AS_Fv2). "
        "Holdings, trades, and cash dividends are loaded from Open Positions, Trades, "
        "and Dividends sections."
    )
    render_import_capabilities_caption()
    import_error = st.session_state.get("pm_ibkr_import_error")
    if import_error:
        st.error(import_error)
    last_summary = st.session_state.get(LAST_IMPORT_SUMMARY_KEY)
    if isinstance(last_summary, dict) and last_summary:
        render_import_result_guidance(last_summary)
        for issue in last_summary.get("issues", []):
            if issue["section"] == "Holdings reconciliation":
                st.info(issue["message"])
    uploaded = st.file_uploader(
        "Activity Statement CSV",
        type=["csv"],
        key="pm_ibkr_file",
    )
    if uploaded is not None:
        st.session_state["pm_ibkr_file_content"] = uploaded.getvalue()
        st.session_state["pm_ibkr_file_name"] = uploaded.name

    content = st.session_state.get("pm_ibkr_file_content")
    if not content:
        st.caption("Upload an Activity Statement CSV to preview and apply the import.")
        return

    mode_label = st.radio(
        "Import mode",
        ["Merge with existing", "Full replace"],
        key="pm_ibkr_mode",
        help=(
            "**Merge** appends new IBKR rows and refreshes matching trades, dividends, "
            "and deposit months. Import multiple statements per year **oldest → newest**; "
            "overlapping months use the larger or combined total (not a duplicate sum). "
            "**Full replace** deletes all portfolio data first."
        ),
    )
    replace_mode = mode_label == "Full replace"
    if replace_mode:
        st.warning(
            "Full replace deletes all holdings, purchases, dividends, deposits, "
            "and monthly totals, then imports this file. If the import fails, "
            "the previous portfolio is restored."
        )
        st.checkbox(
            "I understand this deletes all portfolio data",
            key="pm_ibkr_replace_confirm",
        )

    file_name = st.session_state.get("pm_ibkr_file_name")
    if file_name:
        st.caption(f"Loaded file: **{file_name}**")

    preview = preview_import(content)
    meta = preview.meta
    if meta.account or meta.period:
        st.markdown(f"**Account:** {meta.account or '—'} · **Period:** {meta.period or '—'}")
    st.markdown(
        f"**{preview.position_count}** positions · **{preview.trade_count}** stock trades · "
        f"**{preview.dividend_count}** dividends · **{preview.deposit_month_count}** deposit months"
    )
    if preview.forex_trades_skipped:
        st.caption(
            f"{preview.forex_trades_skipped} FX currency trades in the file were skipped "
            "(only USD stock trades import)."
        )
    if preview.symbols:
        st.caption("Symbols: " + ", ".join(preview.symbols))

    if preview.excluded_dividends:
        st.warning(
            f"{len(preview.excluded_dividends)} dividend entries will be excluded from paid receipts."
        )
        for entry in preview.excluded_dividends:
            st.write(f"{entry['symbol']} · {entry['date']} — {entry['reason']}")

    reconcile_positions = (
        not replace_mode
        and not preview.blocking
        and preview.can_reconcile_positions
        and st.checkbox(
            "Use this statement as my complete current IBKR positions",
            key=f"pm_ibkr_reconcile_{content_fingerprint(content)}",
            help=(
                "Select this for your latest statement when Open Positions lists all your "
                "current IBKR USD stocks. Previously imported positions absent from the list "
                "will be removed from open holdings. Their trades and dividends are kept."
            ),
        )
    )

    for issue in preview.issues:
        if issue.level == ImportIssueLevel.ERROR:
            st.error(issue.message)
        elif issue.level == ImportIssueLevel.WARNING:
            st.warning(issue.message)
        else:
            st.info(issue.message)

    apply_disabled = (
        has_active_jobs()
        or preview.blocking
        or (replace_mode and not st.session_state.get("pm_ibkr_replace_confirm"))
    )
    if st.button("Apply import", type="primary", key="pm_ibkr_apply", disabled=apply_disabled):
        mode = ImportMode.REPLACE if replace_mode else ImportMode.MERGE
        job = schedule_ibkr_import(
            content, mode=mode, meta=meta, reconcile_positions=reconcile_positions
        )
        if job:
            st.session_state.pop("pm_ibkr_import_error", None)
            track_guidance_event("broker_import_started", session=st.session_state)
            st.toast("Import started. See Background tasks for progress.")
            st.rerun()
        else:
            st.warning("Wait for the active background task to finish before importing.")


def apply_ibkr_import_result(payload: dict) -> None:
    """Apply a completed import on the Streamlit thread and schedule its refresh."""
    from services.ibkr_activity_parser import ImportIssueLevel
    from services.next_best_action import ReconciliationStatus
    from services.portfolio_onboarding import LAST_IMPORT_SUMMARY_KEY
    from services.portfolio_session import invalidate_holdings_cache
    from ui.user_guidance import persist_import_apply_guidance

    result = payload.get("result")
    meta = payload.get("meta")
    issues = result.issues if result is not None else []
    warnings = sum(1 for issue in issues if issue.level == ImportIssueLevel.WARNING)
    errors = sum(1 for issue in issues if issue.level == ImportIssueLevel.ERROR)
    success = bool(result is not None and result.accepted)
    rejected = int(result.dividend_rows_rejected or 0) if result is not None else 0
    error = payload.get("error")
    if not success:
        error = error or (
            "Import blocked by validation errors."
            if errors
            else "Import did not write any portfolio data."
        )
        st.session_state["pm_ibkr_import_error"] = f"Import failed: {error}"
    else:
        st.session_state.pop("pm_ibkr_import_error", None)
        st.session_state.pop("pm_ibkr_file_content", None)
        st.session_state.pop("pm_ibkr_file_name", None)

    summary = persist_import_apply_guidance(
        successful=success,
        failed=not success,
        imported_records=(
            result.holdings_upserted
            + result.trades_imported
            + result.dividends_imported
            + result.deposits_imported
        )
        if success
        else 0,
        skipped_duplicates=(
            result.trade_rows_duplicates + result.dividend_rows_duplicates
            if result is not None
            else 0
        ),
        updated_records=result.dividend_rows_updated if result is not None else 0,
        warning_count=warnings + rejected,
        blocking_error_count=errors or (1 if error else 0),
        reconciliation_status=(
            ReconciliationStatus.FAILED
            if not success
            else ReconciliationStatus.WARNING
            if warnings or rejected
            else ReconciliationStatus.SUCCESS
        ),
        date_range=getattr(meta, "period", None),
        currencies=[meta.base_currency] if meta and meta.base_currency else [],
        broker_account_masked=_mask_broker_account(getattr(meta, "account", None)),
        issues=[
            {
                "level": issue.level.value,
                "section": issue.section or "Import",
                "message": issue.message,
            }
            for issue in issues
        ],
        excluded_dividends=list(result.excluded_dividends) if result is not None else [],
        details_available=result is not None,
    )
    st.session_state[LAST_IMPORT_SUMMARY_KEY] = summary
    invalidate_holdings_cache()
    schedule_portfolio_reload(live_prices=False, sections=["all"])
    if success:
        st.toast("Import complete. Updating the portfolio in the background.")
    else:
        st.toast("Import failed. See Manage portfolio for details.")


def render_tab_refresh_button(
    section: str,
    *,
    on_refresh: Callable[[], None] | None = None,
) -> None:
    """Small Update control aligned with tab headers."""
    from services.portfolio_refresh import make_section_refresher

    callback = on_refresh or make_section_refresher(section)
    if st.button(
        "Update", key=f"portfolio_refresh_{section}", help="Reload this tab with latest data"
    ):
        callback()
