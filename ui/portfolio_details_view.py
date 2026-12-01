"""
Portfolio details page for the Streamlit application.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from data_ingestion.deposits_store import MonthlyDeposit
from models.stock import StockData
from services.dividend_timing import classify_dividend_timing
from services.portfolio_allocation_service import PortfolioAllocationService, unpriced_tickers
from services.portfolio_analysis_preload import PortfolioAnalysisPreload
from services.portfolio_attention_service import (
    PortfolioAttentionService,
    normalize_attention_summary,
)
from services.portfolio_benchmark_service import BENCHMARKS, PortfolioBenchmarkService
from services.portfolio_dashboard_service import PortfolioDashboardService
from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_dividend_calendar import (
    build_portfolio_dividend_calendar,
    create_month_comparison_chart,
    create_month_payers_chart,
    enrich_calendar_with_receipts,
    month_comparison_change_pct,
)
from services.portfolio_dividend_growth_service import (
    SINCE_YEAR,
    PortfolioDividendGrowthService,
)
from services.portfolio_dividend_income_service import PortfolioDividendIncomeService
from services.portfolio_purchase_journal_service import PortfolioPurchaseJournalService
from services.portfolio_zone_overview import (
    ZONE_CATEGORY_META,
    build_zone_dataframe,
    create_category_count_chart,
    create_position_zone_chart,
    summarize_categories,
    tickers_missing_zones,
)
from services.scoring import ScoringService
from ui.charts import show_chart
from ui.components import UIComponents
from ui.dividend_timing_display import dividend_timing_legend, render_dividend_timing_dataframe
from ui.portfolio_home import PORTFOLIO_VIEW_HOLDING, PORTFOLIO_VIEW_OVERVIEW
from ui.portfolio_manage_panel import render_tab_refresh_button
from ui.portfolio_risk_panel import (
    SESSION_SUMMARY_KEY,
    get_cached_attention_summary,
    refresh_portfolio_risks,
)
from ui.theme import (
    PORTFOLIO_TAB_SCOPES,
    current_portfolio_section_key,
    portfolio_data_ready,
    portfolio_section_ready,
    render_portfolio_status_line,
)
from ui.views import SingleStockView
from utils.formatting import format_currency, format_large_number


def _render_fx_progress_rows() -> None:
    from services.background_jobs import list_jobs
    from services.deferred_startup import JOB_FX_HISTORY, schedule_fx_history
    from services.fx_rate_service import cached_fx_history_status

    jobs = [job for job in list_jobs() if job.kind == JOB_FX_HISTORY]
    if not jobs:
        source, _ = cached_fx_history_status()
        if source == "unavailable":
            st.warning("Exchange-rate history is unavailable from ECB and Yahoo.")
            if st.button("Retry exchange rates", key="fx_history_retry"):
                schedule_fx_history(force=True)
                st.rerun()
        return
    job = jobs[-1]
    if job.status in ("queued", "running"):
        st.progress(job.progress, text=f"EUR/USD history — {job.message}")
        if job.recent_activity:
            st.caption("Exchange-rate activity")
            st.text("\n".join(job.recent_activity))
    elif job.status == "done":
        st.success(f"Exchange-rate history ready — {job.message}")
    elif job.status == "error":
        st.warning(f"Exchange-rate lookup failed: {job.error or 'No rates returned.'}")
        if st.button("Retry exchange rates", key="fx_history_retry"):
            schedule_fx_history(force=True)
            st.rerun()


@st.fragment(run_every=timedelta(seconds=2))
def _poll_fx_progress() -> None:
    from services.background_jobs import list_jobs
    from services.deferred_startup import JOB_FX_HISTORY, apply_background_results
    from ui.sidebar_progress_panel import _RERUN_KINDS

    applied = apply_background_results()
    if any(kind in _RERUN_KINDS for kind in applied):
        st.rerun()
    jobs = [job for job in list_jobs() if job.kind == JOB_FX_HISTORY]
    if (
        jobs
        and jobs[-1].status == "error"
        and st.session_state.get("_fx_history_error_seen") != jobs[-1].id
    ):
        st.session_state["_fx_history_error_seen"] = jobs[-1].id
        st.rerun()
    _render_fx_progress_rows()


def _prepare_fx_history() -> tuple[bool, bool]:
    from services.background_jobs import list_jobs
    from services.deferred_startup import JOB_FX_HISTORY, apply_background_results
    from services.fx_rate_service import load_eur_usd_market_series
    from ui.sidebar_progress_panel import _RERUN_KINDS

    ready = bool(load_eur_usd_market_series())
    jobs = [job for job in list_jobs() if job.kind == JOB_FX_HISTORY]
    if (
        jobs
        and jobs[-1].status == "done"
        and not jobs[-1].applied
        and any(kind in _RERUN_KINDS for kind in apply_background_results())
    ):
        st.rerun()
    loading = bool(jobs and jobs[-1].status in ("queued", "running"))
    if loading:
        _poll_fx_progress()
    else:
        _render_fx_progress_rows()
    return ready, loading


def _deposit_history_jobs() -> list:
    from services.background_jobs import list_jobs
    from services.deferred_startup import (
        JOB_BENCHMARK_PRICES,
        JOB_DEPOSIT_VALUATIONS,
        JOB_FX_HISTORY,
    )

    kinds = {JOB_BENCHMARK_PRICES, JOB_DEPOSIT_VALUATIONS, JOB_FX_HISTORY}
    latest = {job.kind: job for job in list_jobs() if job.kind in kinds}
    return list(latest.values())


def _describe_usd_history(evolution: pd.DataFrame, *, loading: bool = False) -> None:
    if evolution.empty:
        return
    missing = evolution[
        evolution["deposit_usd"].isna()
        | (evolution["portfolio_eur"].notna() & evolution["portfolio_usd"].isna())
    ]
    if not missing.empty and loading:
        st.info("Some USD history will update when the exchange-rate lookup finishes.")
    elif not missing.empty:
        labels = [str(label) for label in missing["label"].tolist()]
        months = ", ".join(labels[:6])
        if len(labels) > 6:
            months += f" and {len(labels) - 6} more"
        st.warning(
            f"USD history is unavailable for {months}: no dated EUR/USD rate was found. "
            "Check the app's internet access or review a broker statement with USD amounts."
        )
    st.caption(
        "EUR history uses dated ECB reference rates when available, then market or "
        "broker-implied rates. Converted amounts are estimates, not broker transaction rates."
    )


def _row_status_badge(row: PortfolioDetailRow) -> str:
    """Build a compact status badge string for display in the holdings table.

    ⏳ = price is stale (background refresh in progress)
    📉 = insufficient price/dividend history for yield charts
    ⚠️ = no dividend history in exposed sources
    ℹ️ = income uses metadata estimate (no payment history)
    """
    parts: list[str] = []
    if getattr(row, "price_stale", False):
        parts.append("⏳")
    if row.yield_history_thin:
        parts.append("📉")
    dividend_status = row.dividend_data_warning
    if "No dividend history found" in dividend_status:
        parts.append("⚠️")
    elif "annual dividend estimate" in dividend_status.lower():
        parts.append("ℹ️")
    return " ".join(parts) if parts else "✓"


def _set_holding_selection(symbol: str, nav_tickers: list[str] | None = None) -> None:
    """Switch to full-page holding analysis for the chosen symbol."""
    from ui.portfolio_home import set_holding_selection

    set_holding_selection(symbol, nav_tickers=nav_tickers)


@st.cache_data(ttl=3600, show_spinner="Loading dividend history for portfolio…")
def _load_dividend_growth(portfolio_key: tuple[Path, str | None, str]):
    from services.portfolio_context import create_portfolio_context

    db_path, _user_id, _fingerprint = portfolio_key
    ctx = create_portfolio_context(db_path=db_path)
    return PortfolioDividendGrowthService(
        portfolio_store=ctx.portfolio, journal_store=ctx.journal
    ).build_symbol_growth()


def _preload_from_session() -> PortfolioAnalysisPreload:
    return PortfolioAnalysisPreload.from_caches(
        st.session_state.get("portfolio_stock_cache", {}),
        st.session_state.get("portfolio_yield_cache", {}),
        st.session_state.get("portfolio_vector_docs", {}),
        st.session_state.get("portfolio_dividend_statuses", {}),
    )


def _resolve_holding_analysis(
    symbol: str,
    preload: PortfolioAnalysisPreload,
) -> tuple[StockData | None, Any | None, Any | None]:
    """
    Resolve stock data, library document, and yield channel for one holding.

    Uses session preload when available; falls back to independent library analysis
    so charts and data-exposure panels work before background preload finishes.
    """
    from services.portfolio_dividend_resolve import load_resolved_portfolio_documents
    from services.stock_analysis_service import load_independent_stock_analysis

    sym = symbol.upper()
    resolved, _statuses = load_resolved_portfolio_documents(
        [sym],
        documents=preload.vector_docs or None,
        stock_data=preload.stock_data,
    )
    vector_doc = resolved.get(sym) or preload.vector_docs.get(sym)
    stock_data = preload.stock_data.get(sym)
    yield_channel = preload.yield_channels.get(sym)

    if stock_data is not None and yield_channel is not None:
        return stock_data, vector_doc, yield_channel

    analysis = load_independent_stock_analysis(sym, document=vector_doc, include_yield_channel=True)
    if analysis is None:
        return stock_data, vector_doc, yield_channel

    return (
        analysis.stock_data or stock_data,
        analysis.document or vector_doc,
        analysis.yield_channel or yield_channel,
    )


def _ensure_yield_preload_if_needed() -> None:
    """Schedule yield-channel preload when automatic background tasks are enabled."""
    if not st.session_state.get("portfolio_fast_loaded"):
        return
    from services.background_task_prefs import auto_background_tasks_enabled

    if not auto_background_tasks_enabled():
        return
    from services.deferred_startup import schedule_yield_preload_if_needed

    schedule_yield_preload_if_needed()


class PortfolioDetailsView:
    """Render the full portfolio details table."""

    @staticmethod
    def _render_tab_header(tab_key: str, *, show_refresh: bool = False) -> None:
        title, _scope = PORTFOLIO_TAB_SCOPES[tab_key]
        if show_refresh:
            col_title, col_refresh = st.columns([6, 1])
            with col_title:
                st.subheader(title)
            with col_refresh:
                render_tab_refresh_button(tab_key)
        else:
            st.subheader(title)

    @staticmethod
    def _rows_to_dataframe(
        rows: list[PortfolioDetailRow], preload: PortfolioAnalysisPreload | None = None
    ) -> pd.DataFrame:
        yield_channels = preload.yield_channels if preload else {}

        def _zone_label(ticker: str) -> str:
            channel = yield_channels.get(ticker)
            if not channel:
                return "—"
            from services.portfolio_zone_overview import zone_to_category

            key = zone_to_category(channel.zone)
            meta = ZONE_CATEGORY_META[key]
            return f"{meta['emoji']} {meta['short']} ({channel.zone})"

        return pd.DataFrame(
            [
                {
                    "Yield Zone": _zone_label(row.ticker),
                    "Company": row.company,
                    "Ticker": row.ticker,
                    "Market CAP": format_large_number(row.market_cap).replace("$", "")
                    if row.market_cap is not None
                    else "N/A",
                    "P/E Ratio": row.pe_ratio,
                    "Shares": row.shares,
                    "Current Price": row.current_price,
                    "Current Value": row.current_value,
                    "Avg Cost/Share": row.avg_cost_per_share,
                    "Acquisition Value": row.acquisition_value,
                    "Profit": row.profit,
                    "Profit %": row.profit_pct,
                    "Est. Avg Price": row.estimated_avg_price,
                    "Medium Price Last 365 Days": row.medium_price_365d,
                    "180 Day Price": row.price_180d,
                    "365 Day Price": row.price_365d,
                    "180": row.change_180d_pct,
                    "365 Day %": row.change_365d_pct,
                    "Weight %": row.weight_pct,
                    "Div Yield %": row.dividend_yield_pct,
                    "Div/Share": row.dividend_per_share,
                    "Income/Year": row.annual_income,
                    "Div Weight %": row.dividend_weight_pct,
                    "Income Weight %": row.income_weight_pct,
                    "Div Paid": row.dividends_paid,
                    "Growth Years": row.growth_years,
                    "Commission": row.commission,
                    "Sector": row.sector,
                    "% of Total Acquisitions": row.acquisition_share_pct,
                    "Evaluare Analisti": row.analyst_rating,
                    "P/FCF": row.price_to_fcf,
                    "Compute Dividend": row.computed_dividend,
                    "Ex Dividend Date": row.ex_dividend_date,
                    "Dividend Pay Date": row.dividend_pay_date,
                    "Data Source": row.data_source,
                    # Status badges: ⏳ = price being refreshed, 📉 = thin history
                    "Status": _row_status_badge(row),
                }
                for row in rows
            ]
        )

    @classmethod
    def _render_portfolio_hero(cls, rows: list[PortfolioDetailRow]) -> None:
        """Compact KPI strip shown above all portfolio sections."""
        from ui.portfolio_summary import render_holdings_summary

        render_holdings_summary(rows, show_positions=True)

    @classmethod
    def _render_quick_holdings(cls, rows: list[PortfolioDetailRow]) -> None:
        """Top holdings as one-click shortcuts into full analysis."""
        ranked = sorted(
            rows,
            key=lambda row: row.current_value or 0.0,
            reverse=True,
        )[:10]
        if not ranked:
            return

        st.markdown("##### Quick open")
        st.caption("Tap a position to open its full dividend analysis page.")
        cols = st.columns(5)
        for index, row in enumerate(ranked):
            label = row.ticker
            value = row.current_value or 0.0
            profit = row.profit_pct
            hint = f"${value:,.0f}"
            if profit is not None:
                hint += f" · {profit:+.1f}%"
            with cols[index % 5]:
                if st.button(
                    label,
                    help=hint,
                    key=f"portfolio_quick_{row.ticker}",
                    use_container_width=True,
                ):
                    _set_holding_selection(
                        row.ticker,
                        nav_tickers=[item.ticker for item in ranked],
                    )

    @staticmethod
    def _render_summary(rows: list[PortfolioDetailRow]) -> None:
        total_value = sum(row.current_value or 0.0 for row in rows)
        total_acquisition = sum(row.acquisition_value for row in rows)
        total_profit = total_value - total_acquisition
        total_income = sum(row.annual_income or 0.0 for row in rows)
        total_dividends_paid = sum(row.dividends_paid for row in rows)

        col1, col2, col3 = st.columns(3)
        col4, col5 = st.columns(2)
        with col1:
            st.metric("Positions", len(rows))
        with col2:
            st.metric("Current value", f"${total_value:,.2f}")
        with col3:
            st.metric("Acquisition", f"${total_acquisition:,.2f}")
        with col4:
            profit_pct = (total_profit / total_acquisition * 100) if total_acquisition else None
            st.metric(
                "Total profit",
                f"${total_profit:,.2f}",
                f"{profit_pct:+.2f}%" if profit_pct is not None else None,
            )
        with col5:
            st.metric("Annual income", f"${total_income:,.2f}")
        st.caption(
            f"Lifetime dividends: ${total_dividends_paid:,.2f} "
            "(broker payments when available; otherwise estimated history)."
        )

    @staticmethod
    def _render_filters(df: pd.DataFrame) -> pd.DataFrame:
        col1, col2, col3 = st.columns(3)
        with col1:
            sectors = sorted(df["Sector"].dropna().unique().tolist())
            selected_sectors = st.multiselect("Sector", sectors, default=sectors)
        with col2:
            tickers = sorted(df["Ticker"].dropna().unique().tolist())
            selected_tickers = st.multiselect("Ticker", tickers, default=tickers)
        with col3:
            search = st.text_input("Search company or ticker")

        filtered = df[df["Sector"].isin(selected_sectors) & df["Ticker"].isin(selected_tickers)]
        if search:
            needle = search.strip().lower()
            filtered = filtered[
                filtered["Company"].str.lower().str.contains(needle, regex=False, na=False)
                | filtered["Ticker"].str.lower().str.contains(needle, regex=False, na=False)
            ]
        return filtered

    @staticmethod
    def _label_for_symbol(rows: list[PortfolioDetailRow], symbol: str) -> str:
        for row in rows:
            if row.ticker == symbol:
                return f"{row.ticker} — {row.company}"
        return symbol

    @classmethod
    def _render_missing_dividend_sources(
        cls,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
    ) -> None:
        """Show payment history gaps for holdings with dividend income."""
        from services.portfolio_context import create_portfolio_context
        from services.portfolio_dividend_cash import (
            collect_dividend_data_warnings,
            render_dividend_data_warnings_streamlit,
            resolve_dividend_documents,
        )

        holdings = create_portfolio_context().portfolio.list_open_holdings()
        if not holdings:
            return
        vector_docs, statuses = resolve_dividend_documents(holdings, preload)
        warnings = collect_dividend_data_warnings(
            holdings,
            vector_docs,
            statuses,
            rows=rows,
        )
        render_dividend_data_warnings_streamlit(warnings)

    @classmethod
    def _render_monthly_dividend_exposure(
        cls,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
    ) -> None:
        """Monthly dividend cash forecast and payer chart with drill-down."""
        from services.portfolio_context import create_portfolio_context
        from services.portfolio_dividend_cash import resolve_dividend_documents

        ctx = create_portfolio_context()
        holdings = ctx.portfolio.list_open_holdings()
        if not holdings:
            return

        vector_docs, _statuses = resolve_dividend_documents(holdings, preload)
        row_dates = {row.ticker: (row.ex_dividend_date, row.dividend_pay_date) for row in rows}
        calendar = build_portfolio_dividend_calendar(
            holdings,
            vector_docs=vector_docs,
            stock_data=preload.stock_data,
            row_dates=row_dates,
            receipt_store=ctx.receipts,
        )

        enrich_calendar_with_receipts(
            calendar,
            holdings,
            receipt_store=ctx.receipts,
        )
        cls._render_missing_dividend_sources(rows, preload)
        current = calendar.current_month
        last = calendar.last_month
        next_month = calendar.next_month

        st.caption(
            "Amounts are in USD before withholding. Last month uses posted IBKR payments "
            "when available. Next month includes scheduled payments and projections."
        )

        this_month_estimate = current.total_cash
        last_month_cash = last.total_cash
        last_month_posted = last.posted_net_cash is not None
        next_month_estimate = next_month.total_cash
        delta_paid_vs_last = None
        if last_month_cash > 0:
            delta_paid_vs_last = month_comparison_change_pct(
                current.received_cash,
                last_month_cash,
            )
        delta_vs_next = next_month_estimate - this_month_estimate

        col1, col2, col3 = st.columns(3)
        col4, col5 = st.columns(2)
        with col1:
            st.metric(
                "This month (est.)",
                f"${this_month_estimate:,.2f}",
                f"{current.payer_count} payers · {current.label}",
                help=(
                    f"Estimated total for {current.label}. "
                    f"Scheduled ${current.scheduled_cash:,.2f}"
                    + (
                        f" · projected ${current.projected_cash:,.2f}"
                        if current.projected_cash
                        else ""
                    )
                    + f" · paid so far ${current.received_cash:,.2f}"
                ),
            )
        with col2:
            st.metric(
                "Paid so far",
                f"${current.received_cash:,.2f}",
                f"{delta_paid_vs_last:+.1f}% vs last month"
                if delta_paid_vs_last is not None
                else f"{current.received_payer_count} received",
                delta_color="normal" if (delta_paid_vs_last or 0) >= 0 else "inverse",
                help="Cash already received this month (imported broker receipts)",
            )
        with col3:
            st.metric(
                "Last month (gross paid)" if last_month_posted else "Last month (est.)",
                f"${last_month_cash:,.2f}",
                f"${last.posted_net_cash:,.2f} net after withholding"
                if last.posted_net_cash is not None
                else f"{last.payer_count} payers · {last.label}",
                delta_color="off",
                help=(
                    "Posted dividend payments from IBKR statements on file."
                    if last_month_posted
                    else "Estimated from dividend history and recorded shares."
                ),
            )
        with col4:
            st.metric(
                "Next month (est.)",
                f"${next_month_estimate:,.2f}",
                f"${next_month.scheduled_cash:,.2f} scheduled · "
                f"${next_month.projected_cash:,.2f} projected",
                delta_color="off",
                help=f"Estimated gross dividends for {next_month.label}",
            )
        with col5:
            monthly_income = sum(row.annual_income or 0.0 for row in rows) / 12.0
            run_rate = monthly_income if monthly_income > 0 else (this_month_estimate * 12)
            st.metric(
                "Monthly income",
                f"${run_rate:,.2f}",
                f"${delta_vs_next:+,.0f} vs this month est.",
                delta_color="normal" if delta_vs_next >= 0 else "inverse",
                help="Portfolio annual dividend income ÷ 12 (same basis as holdings table)",
            )

        comparison = create_month_comparison_chart(calendar)
        if comparison:
            show_chart(comparison, width="stretch", key="portfolio_monthly_comparison")

        payers_chart = create_month_payers_chart(current)
        if payers_chart:
            show_chart(payers_chart, width="stretch", key="portfolio_monthly_payers")
        elif current.payer_count == 0:
            st.info("No dividend payments expected this month based on available history.")

        st.markdown(f"#### Paying this month ({current.label})")
        dividend_timing_legend()
        if not current.holdings:
            st.caption("No holdings matched the current-month dividend schedule.")
        else:
            today = calendar.reference_date
            payer_rows = []
            for item in current.holdings:
                payer_rows.append(
                    {
                        "Ticker": item.symbol,
                        "Company": item.company,
                        "Timing": classify_dividend_timing(
                            today=today,
                            ex_date=item.ex_date,
                            pay_date=item.payment_date,
                            status=item.status,
                        ),
                        "Ex-Date": item.ex_date,
                        "Pay Date": item.payment_date,
                        "Per Share": item.per_share,
                        "Shares": item.shares,
                        "Expected Cash": item.expected_cash,
                    }
                )
            payer_df = pd.DataFrame(payer_rows)
            payer_selection = render_dividend_timing_dataframe(
                payer_df,
                table_key="portfolio_monthly_payer_table",
            )
            selected = getattr(getattr(payer_selection, "selection", None), "rows", None)
            if selected:
                _set_holding_selection(
                    payer_df.iloc[selected[0]]["Ticker"],
                    nav_tickers=[item.symbol for item in current.holdings],
                )

        last_month_basis = "IBKR payments" if last_month_posted else "estimated"
        with st.expander(f"Last month detail — {last.label} ({last_month_basis})"):
            if not last.holdings:
                st.write("No dividend payments estimated for this month.")
            else:
                detail = pd.DataFrame(
                    [
                        {
                            "Ticker": item.symbol,
                            "Company": item.company,
                            "Timing": classify_dividend_timing(
                                today=calendar.reference_date,
                                ex_date=item.ex_date,
                                pay_date=item.payment_date,
                                status=item.status,
                            ),
                            "Pay Date": item.payment_date,
                            "Per Share": item.per_share,
                            "Shares": item.shares,
                            (
                                "Received" if last_month_posted else "Expected Cash"
                            ): item.expected_cash,
                        }
                        for item in last.holdings
                    ]
                )
                render_dividend_timing_dataframe(
                    detail,
                    table_key="portfolio_last_month_dividends",
                    on_select=False,
                )

        with st.expander(f"Next month detail — {next_month.label} (expected)"):
            if not next_month.holdings:
                st.write("No expected payers.")
            else:
                detail = pd.DataFrame(
                    [
                        {
                            "Ticker": item.symbol,
                            "Company": item.company,
                            "Timing": "Projected (estimated)"
                            if item.status == "projected"
                            else classify_dividend_timing(
                                today=calendar.reference_date,
                                ex_date=item.ex_date,
                                pay_date=item.payment_date,
                                status=item.status,
                            ),
                            "Per Share": item.per_share,
                            "Shares": item.shares,
                            "Expected Cash": item.expected_cash,
                            "Ex-Date": item.ex_date,
                            "Pay Date": item.payment_date,
                        }
                        for item in next_month.holdings
                    ]
                )
                render_dividend_timing_dataframe(
                    detail,
                    table_key="portfolio_next_month_dividends",
                    on_select=False,
                )

    @classmethod
    def _render_zone_overview(
        cls,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
        filtered_tickers: list[str],
    ) -> None:
        """Green / yellow / red yield-zone chart with drill-down into holding analysis."""
        if not st.session_state.get("portfolio_analysis_ready"):
            return

        visible = [row for row in rows if row.ticker in filtered_tickers]
        labels = {row.ticker: row.company for row in visible}
        weights = {row.ticker: row.weight_pct for row in visible if row.weight_pct is not None}
        channels = {
            ticker: preload.yield_channels[ticker]
            for ticker in filtered_tickers
            if ticker in preload.yield_channels
        }
        zone_df = build_zone_dataframe(channels, labels=labels, weights=weights)

        st.markdown("##### Yield zone map")
        st.caption(
            "Based on Geraldine Weiss dividend yield channels: "
            "**green** = buy zone (yield above history), "
            "**yellow** = fair value, "
            "**red** = caution or expensive. "
            "Click a chart point or table row to open full-page holding analysis."
        )

        if zone_df.empty:
            missing = tickers_missing_zones(filtered_tickers, preload.yield_channels)
            st.warning(
                "No yield-channel data for the current selection. "
                f"Missing: {', '.join(missing[:12])}" + ("…" if len(missing) > 12 else "")
            )
            return

        counts = summarize_categories(zone_df)
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.metric(
                f"{ZONE_CATEGORY_META['green']['emoji']} Green",
                counts["green"],
                help="Deep Value or Value — yield above historical norms",
            )
        with c2:
            st.metric(
                f"{ZONE_CATEGORY_META['yellow']['emoji']} Yellow",
                counts["yellow"],
                help="Fair Value — yield near long-term median",
            )
        with c3:
            st.metric(
                f"{ZONE_CATEGORY_META['red']['emoji']} Red",
                counts["red"],
                help="Caution or Expensive — yield below historical norms",
            )
        with c4:
            st.metric("Analyzed", len(zone_df), help="Holdings with yield-channel data")

        category_options = ["Green", "Yellow", "Red"]
        default_categories = st.session_state.get(
            "portfolio_zone_filter",
            category_options,
        )
        selected_categories = st.multiselect(
            "Filter by zone color",
            category_options,
            default=[c for c in default_categories if c in category_options] or category_options,
            key="portfolio_zone_filter_select",
        )
        st.session_state["portfolio_zone_filter"] = selected_categories

        display_df = zone_df[zone_df["Category"].isin(selected_categories)]
        if display_df.empty:
            st.info("No holdings match the selected zone colors.")
            return

        chart_left, chart_right = st.columns([1, 2])
        with chart_left:
            pie = create_category_count_chart(display_df)
            if pie:
                pie_event = show_chart(
                    pie,
                    width="stretch",
                    key="portfolio_zone_pie",
                    on_select="rerun",
                    selection_mode="points",
                )
                cls._apply_plotly_zone_selection(pie_event, display_df)
        with chart_right:
            bar = create_position_zone_chart(display_df)
            if bar:
                bar_event = show_chart(
                    bar,
                    width="stretch",
                    key="portfolio_zone_bar",
                    on_select="rerun",
                    selection_mode="points",
                )
                cls._apply_plotly_zone_selection(bar_event, display_df)

        st.markdown("#### Holdings by zone — select to drill down")
        zone_table = display_df[
            [
                "Ticker",
                "Company",
                "Category",
                "Zone",
                "Current Yield %",
                "Median Yield %",
                "Percentile",
                "Gap to Fair %",
                "Portfolio Weight %",
            ]
        ].copy()
        zone_table["Gap to Fair %"] = zone_table["Gap to Fair %"].map(
            lambda value: f"{value:+.1f}%" if pd.notna(value) else "N/A"
        )
        zone_table["Portfolio Weight %"] = zone_table["Portfolio Weight %"].map(
            lambda value: f"{value:.2f}%" if pd.notna(value) else "N/A"
        )

        zone_selection = st.dataframe(
            zone_table,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="portfolio_zone_table",
        )
        zone_rows = getattr(getattr(zone_selection, "selection", None), "rows", None)
        if zone_rows:
            ticker = display_df.iloc[zone_rows[0]]["Ticker"]
            _set_holding_selection(ticker, nav_tickers=display_df["Ticker"].tolist())

    @staticmethod
    def _apply_plotly_zone_selection(event: Any, zone_df: pd.DataFrame) -> None:
        """Set drill-down ticker from a plotly chart click."""
        if event is None or zone_df.empty:
            return
        selection = getattr(event, "selection", None)
        if not selection:
            return
        points = getattr(selection, "points", None) or selection.get("points", [])
        if not points:
            return
        point = points[0]
        custom = (
            point.get("customdata")
            if isinstance(point, dict)
            else getattr(point, "customdata", None)
        )
        nav = zone_df["Ticker"].tolist()
        if custom is not None and len(custom) > 0:
            _set_holding_selection(str(custom[0]), nav_tickers=nav)
            return
        label = point.get("y") if isinstance(point, dict) else getattr(point, "y", None)
        if label:
            for _, row in zone_df.iterrows():
                if row["Ticker"] in str(label):
                    _set_holding_selection(row["Ticker"], nav_tickers=nav)
                    break

    @classmethod
    def _render_holding_focus(
        cls, rows: list[PortfolioDetailRow], preload: PortfolioAnalysisPreload
    ) -> None:
        """Full-page dividend analysis for one holding or S&P research pick."""
        research_mode = bool(st.session_state.get("portfolio_research_mode"))
        current_tickers = [row.ticker for row in rows if row.shares > 0]
        nav_tickers: list[str] = st.session_state.get("portfolio_nav_tickers") or current_tickers
        if not research_mode:
            current = set(current_tickers)
            nav_tickers = [ticker for ticker in nav_tickers if ticker in current] or current_tickers
            st.session_state["portfolio_nav_tickers"] = nav_tickers
        if not nav_tickers:
            st.session_state["portfolio_view_mode"] = PORTFOLIO_VIEW_OVERVIEW
            st.session_state.pop("portfolio_research_mode", None)
            st.rerun()

        selected_symbol = (st.session_state.get("portfolio_selected_symbol") or "").upper()
        if selected_symbol not in nav_tickers:
            selected_symbol = nav_tickers[0].upper()
            st.session_state["portfolio_selected_symbol"] = selected_symbol
        if st.session_state.get("portfolio_holding_nav_symbol") not in nav_tickers:
            st.session_state.pop("portfolio_holding_nav_symbol", None)

        nav_bar = st.columns([1, 5, 2])
        with nav_bar[0]:
            if st.button("← Home", type="primary", use_container_width=True):
                from ui.portfolio_home import navigate_to_portfolio_home

                navigate_to_portfolio_home()
        with nav_bar[2]:
            nav_label = "Switch S&P ticker" if research_mode else "Switch holding"
            selected_symbol = st.selectbox(
                nav_label,
                options=nav_tickers,
                index=nav_tickers.index(selected_symbol),
                format_func=(
                    (lambda symbol: symbol)
                    if research_mode
                    else (lambda symbol: cls._label_for_symbol(rows, symbol))
                ),
                key="portfolio_holding_nav_symbol",
            )
            st.session_state["portfolio_selected_symbol"] = selected_symbol.upper()
        with nav_bar[1]:
            if research_mode:
                st.subheader(f"S&P research · {selected_symbol}")
                st.caption(
                    "Decision analysis from the shared market library — "
                    "add the ticker under **Manage portfolio** to track a position."
                )
            else:
                st.subheader(cls._label_for_symbol(rows, selected_symbol))
                charts_ready = len(preload.yield_channels)
                st.caption(
                    f"Full holding analysis · {charts_ready} of {len(preload.stock_data)} "
                    "holdings with preloaded charts"
                )

        if research_mode:
            cls._render_sp500_research_analysis(selected_symbol, preload)
            return

        if not st.session_state.get("portfolio_analysis_ready"):
            st.caption(
                "Yield charts are loading in the background — analysis below uses the "
                "shared library and live fallback where needed."
            )

        stock_data, vector_doc, yield_channel = _resolve_holding_analysis(
            selected_symbol,
            preload,
        )
        if stock_data is None:
            st.error(
                f"Could not load analysis for **{selected_symbol}**. "
                "Run **Backfill thin history** in the **admin console** or "
                "`python ingest_data.py --backfill-history` on the server."
            )
            return

        SingleStockView.render_analysis_for_symbol(
            selected_symbol,
            show_sector=False,
            data=stock_data,
            yield_channel_data=yield_channel,
            vector_doc=vector_doc,
        )

        focus_row = next((row for row in rows if row.ticker == selected_symbol), None)
        if focus_row is None and rows:
            focus_row = rows[0]
        if focus_row is not None:
            cls._render_portfolio_holding_comparison(
                selected_symbol,
                focus_row,
                rows,
                preload,
                nav_tickers,
            )

    @classmethod
    def _render_sp500_research_analysis(
        cls,
        symbol: str,
        preload: PortfolioAnalysisPreload,
    ) -> None:
        """Load and display analysis for a symbol chosen from the S&P list (not necessarily held)."""
        from services.shared_market_db import get_document
        from services.sp500_peers_service import find_sector_peers

        symbol = symbol.upper()
        with st.spinner(f"Loading analysis for {symbol}…"):
            from services.stock_analysis_service import load_independent_stock_analysis

            cached_doc = preload.vector_docs.get(symbol) or get_document(symbol)
            analysis = load_independent_stock_analysis(
                symbol,
                document=cached_doc,
                include_yield_channel=True,
            )
            if analysis is None:
                data = None
                vector_doc = cached_doc
                yield_channel = None
            else:
                data = analysis.stock_data
                vector_doc = analysis.document or cached_doc
                yield_channel = analysis.yield_channel or preload.yield_channels.get(symbol)

        if not data:
            st.error(
                f"Could not load data for {symbol}. "
                "Run S&P ingest on the server or check the ticker."
            )
            return

        SingleStockView.render_analysis_for_symbol(
            symbol,
            show_sector=True,
            data=data,
            yield_channel_data=yield_channel,
            vector_doc=vector_doc,
        )

        from services.portfolio_context import create_portfolio_context

        portfolio_symbols = {
            holding.symbol.upper()
            for holding in create_portfolio_context().portfolio.list_open_holdings()
        }
        if symbol in portfolio_symbols:
            st.info(
                f"{symbol} is already in your portfolio — use **Holdings** for position context."
            )

        peers = find_sector_peers(
            sector=data.sector or "",
            exclude_symbols=[symbol],
            portfolio_symbols=portfolio_symbols,
            max_peers=3,
        )
        if peers:
            st.divider()
            st.markdown("##### Compare with other S&P names (same sector)")
            st.caption("From the shared library — not limited to your holdings.")
            current_entry = cls._peer_dict_from_stock(data)
            ranked = [current_entry] + peers
            table_rows = [
                UIComponents._build_comparison_row(
                    peer,
                    is_current=peer["symbol"].upper() == symbol.upper(),
                )
                for peer in ranked
            ]
            UIComponents._display_comparison_table(table_rows)

        with st.expander("Pick another S&P ticker", expanded=False):
            from ui.sp500_research_picker import render_sp500_research_picker

            render_sp500_research_picker(key_prefix="research_inline")

    @staticmethod
    def _peer_dict_from_stock(data: StockData) -> dict[str, Any]:
        peer_score = ScoringService.calculate_score(data)
        div_streak = data.dividend_history.consecutive_years if data.dividend_history else None
        div_cagr = data.dividend_history.cagr_5y if data.dividend_history else None
        return {
            "symbol": data.symbol,
            "name": data.name,
            "score": peer_score,
            "dividend_yield_pct": data.dividend_yield_pct,
            "trailing_pe": data.trailing_pe,
            "payout_ratio_pct": data.payout_ratio_pct,
            "roe_pct": data.roe_pct,
            "debt_to_equity": data.debt_to_equity,
            "div_streak": div_streak,
            "div_cagr": div_cagr,
            "dividend_tier": data.dividend_tier,
        }

    @classmethod
    def _render_portfolio_holding_comparison(
        cls,
        symbol: str,
        row: PortfolioDetailRow,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
        nav_tickers: list[str],
    ) -> None:
        """Compare the active holding with other positions in the same sector."""
        from services.portfolio_holding_peers import collect_portfolio_sector_peers

        sector, peers, current_data = collect_portfolio_sector_peers(
            symbol,
            row,
            rows,
            preload,
            stock_to_peer=cls._peer_dict_from_stock,
        )
        if not sector:
            return

        st.divider()
        st.markdown("##### Compare with other holdings (same sector)")
        if not peers:
            st.info(
                f"No other holdings in **{sector}** yet. "
                "Add another position in this sector to compare side by side."
            )
            return

        peers.sort(key=lambda item: item["score"], reverse=True)
        ranked: list[dict[str, Any]] = []
        if current_data:
            ranked.append(cls._peer_dict_from_stock(current_data))
        ranked.extend(peers)

        table_rows = [
            UIComponents._build_comparison_row(
                peer,
                is_current=peer["symbol"].upper() == symbol.upper(),
            )
            for peer in ranked
        ]
        UIComponents._display_comparison_table(table_rows)

        peer_cols = st.columns(min(len(peers), 4))
        for index, peer in enumerate(peers[:4]):
            peer_symbol = peer["symbol"]
            with peer_cols[index % len(peer_cols)]:
                if st.button(
                    f"Open {peer_symbol}",
                    key=f"portfolio_peer_{symbol}_{peer_symbol}",
                    use_container_width=True,
                ):
                    _set_holding_selection(peer_symbol, nav_tickers=nav_tickers)

    @classmethod
    def _render_dividend_timing_table(
        cls, rows: list[PortfolioDetailRow], timing_df: pd.DataFrame, *, table_key: str
    ) -> None:
        if timing_df.empty:
            return
        selection = render_dividend_timing_dataframe(
            timing_df,
            table_key=table_key,
        )
        selected_rows = getattr(getattr(selection, "selection", None), "rows", None)
        if selected_rows:
            ticker = timing_df.iloc[selected_rows[0]]["Ticker"]
            nav = [row.ticker for row in rows]
            _set_holding_selection(ticker, nav_tickers=nav)

    @classmethod
    def _render_attention_table(
        cls, rows: list[PortfolioDetailRow], watch_df: pd.DataFrame, *, table_key: str
    ) -> None:
        if watch_df.empty:
            return
        selection = st.dataframe(
            watch_df,
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=table_key,
            column_config={
                "Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                "Profit %": st.column_config.NumberColumn(format="%+.2f%%"),
            },
        )
        selected_rows = getattr(getattr(selection, "selection", None), "rows", None)
        if selected_rows:
            ticker = watch_df.iloc[selected_rows[0]]["Ticker"]
            nav = [row.ticker for row in rows]
            _set_holding_selection(ticker, nav_tickers=nav)

    @classmethod
    def _render_attention_watchlist(
        cls, rows: list[PortfolioDetailRow], preload: PortfolioAnalysisPreload
    ) -> None:
        """Dividend timing list + risk watchlist (negative signals only)."""
        service = PortfolioAttentionService()
        include_news = st.checkbox(
            "Scan recent news for risk-flagged tickers (slower)",
            value=False,
            key="portfolio_attention_include_news",
            help="Fetches headlines for up to 15 tickers on the risk watchlist.",
        )

        summary = get_cached_attention_summary()
        if include_news:
            with st.spinner("Fetching news for risk-flagged tickers…"):
                summary = refresh_portfolio_risks(
                    force=True,
                    include_news=True,
                    rows=rows,
                    preload=preload,
                )
        elif summary is None:
            summary = service.build_summary(rows, preload)
            from services.portfolio_risk_monitor_service import PortfolioRiskMonitorService

            st.session_state[SESSION_SUMMARY_KEY] = PortfolioRiskMonitorService.summary_to_store(
                summary
            )
        else:
            summary = summary or service.build_summary(rows, preload)

        summary = normalize_attention_summary(summary)
        if summary is None:
            st.warning("Attention data is not available yet. Refresh the risk scan in the sidebar.")
            return

        from ui.user_guidance import mark_upcoming_dividends_viewed, render_actionable_empty_state

        mark_upcoming_dividends_viewed()
        st.markdown("##### Dividend calendar (upcoming)")
        st.caption(
            "Ex-dividend and payment dates coming up — informational only, not a risk score."
        )
        dividend_df = service.to_dataframe(summary, list_kind="dividend")
        if summary.dividend_total == 0:
            render_actionable_empty_state(
                title="No upcoming dividends available",
                description=(
                    "Upcoming payments appear after dividend declarations or estimates "
                    "are available for your current holdings."
                ),
                icon="📅",
                primary_action_label="Review holdings",
                primary_action_route="holdings",
                secondary_action_label="Dividend terms",
                secondary_action_route="help:dividends",
                key_prefix="empty_upcoming_divs",
            )
        else:
            d1, d2 = st.columns(2)
            d1.metric("Upcoming events", summary.dividend_total)
            d2.metric("Ex-date within 3 weeks", summary.dividend_upcoming_ex_count)
            dividend_timing_legend()
            cls._render_dividend_timing_table(
                rows, dividend_df, table_key="portfolio_dividend_attention_table"
            )

        st.divider()
        st.markdown("##### Buy opportunities")
        st.caption(
            "Holdings in green / deep-value yield zones with supportive signals — "
            "high priority means a strong fit to research for a buy."
        )
        opp_df = service.to_dataframe(summary, list_kind="opportunity")
        if summary.opportunity_total == 0:
            st.info("No buy-zone opportunities flagged with the current rules.")
        else:
            o1, o2 = st.columns(2)
            o1.metric("Opportunities", summary.opportunity_total)
            o2.metric("High priority", summary.high_count)
            cls._render_attention_table(rows, opp_df, table_key="portfolio_opportunity_table")

        st.divider()
        st.markdown("##### High-risk watchlist")
        st.caption(
            "Only material, compounded issues — deep losses, sell ratings, "
            "expensive yield zones while underwater, and optional bearish news."
        )
        risk_df = service.to_dataframe(summary, list_kind="risk")

        if summary.total == 0:
            st.success("No high-risk holdings right now.")
        else:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("High risk", summary.total)
            by_cat = summary.by_category
            c2.metric("Exposure", by_cat.get("Exposure", 0))
            c3.metric("Estimates", by_cat.get("Estimates", 0))
            c4.metric("News", by_cat.get("News", 0))
            cls._render_attention_table(rows, risk_df, table_key="portfolio_attention_table")

        with st.expander("What triggers each list?"):
            st.markdown(
                """
                **Dividend calendar** — upcoming ex-dates and payment dates (row colors,
                not severity). Paid events are omitted from this list.

                **Buy opportunities** — deep value / value yield zones, price below
                fair-yield level, buy-rated analysts, dividend safety, and growth streak.

                **High-risk watchlist** — only high-severity compounded problems
                (not single minor signals). News scan applies to names already at risk.
                """
            )

    @classmethod
    def _render_allocations(
        cls,
        rows: list[PortfolioDetailRow],
        *,
        key_prefix: str = "portfolio",
    ) -> None:
        """Sector and market-cap bucket charts (requires loaded holdings)."""
        allocation = PortfolioAllocationService()
        sector_df = allocation.sector_allocation(rows)
        cap_df = allocation.market_cap_allocation(rows)

        if sector_df.empty and cap_df.empty:
            st.warning("No position values available for allocation.")
            return

        st.markdown("##### Sector & market cap")
        st.caption(
            "Weights by **current position value** (USD). "
            "A holding with no price is listed below and left out of the weights. "
            "Market cap: **$1B–$10B**, **$10B–$200B**, **> $200B** (source: analysed stocks / Yahoo)."
        )
        missing_prices = unpriced_tickers(rows)
        if missing_prices:
            st.caption("No price, excluded from these weights: " + ", ".join(missing_prices))

        chart_left, chart_right = st.columns(2)
        with chart_left:
            sector_pie = allocation.create_sector_pie(rows)
            if sector_pie:
                show_chart(
                    sector_pie,
                    width="stretch",
                    key=f"{key_prefix}_sector_pie",
                )
        with chart_right:
            cap_pie = allocation.create_market_cap_pie(rows)
            if cap_pie:
                show_chart(
                    cap_pie,
                    width="stretch",
                    key=f"{key_prefix}_mcap_pie",
                )

        sector_bar = allocation.create_sector_bar(rows)
        if sector_bar:
            show_chart(
                sector_bar,
                width="stretch",
                key=f"{key_prefix}_sector_bar",
            )

        table_left, table_right = st.columns(2)
        with table_left:
            st.markdown("**Sectors**")
            st.dataframe(
                sector_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Value USD": st.column_config.NumberColumn(format="$%.2f"),
                    "Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                },
            )
        with table_right:
            st.markdown("**Market cap**")
            display_cap = cap_df.drop(columns=["Bucket"], errors="ignore")
            st.dataframe(
                display_cap,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Value USD": st.column_config.NumberColumn(format="$%.2f"),
                    "Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                },
            )

        with st.expander("Holdings by market-cap bucket"):
            detail = allocation.holdings_by_bucket(rows)
            st.dataframe(
                detail,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Market cap (B)": st.column_config.NumberColumn(format="%.2f"),
                    "Value USD": st.column_config.NumberColumn(format="$%.2f"),
                    "Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                },
            )

    @classmethod
    def _render_dashboard_page(
        cls,
        rows: list[PortfolioDetailRow] | None = None,
        preload: PortfolioAnalysisPreload | None = None,
        *,
        compact: bool = False,
    ) -> None:
        """High-level portfolio dashboard with monthly evolution since inception."""
        _ensure_yield_preload_if_needed()
        if preload is None or st.session_state.get("portfolio_fast_loaded"):
            preload = _preload_from_session()

        from services.dividend_terminology import term_help
        from services.portfolio_month_dividends import cached_current_month_paid_dividends

        month_paid = cached_current_month_paid_dividends(rows=rows, preload=preload)
        # Home already shows this month's receipts above the dashboard charts.
        if month_paid is not None and not compact:
            st.markdown("##### Dividends received this month")
            st.caption(
                "Open holdings only. Receipts for sold positions stay in dividend history "
                "and are not included in this month card."
            )
            paid_row1_a, paid_row1_b, paid_row1_c = st.columns(3)
            no_payments = month_paid.payer_count == 0 and month_paid.gross_usd <= 0
            gross_value = "—" if no_payments else f"${month_paid.gross_usd:,.2f}"
            net_label = "Net (est.)" if month_paid.net_is_estimate else "Net received"
            tax_label = "Withholding (est.)" if month_paid.net_is_estimate else "Withholding"
            with paid_row1_a:
                st.metric(
                    "Gross received",
                    gross_value,
                    "No payments recorded" if no_payments else month_paid.through_label,
                    help=(
                        f"{term_help('gross_dividend')} "
                        f"{term_help('received_dividend')} "
                        f"Pay date in {month_paid.month_label}, "
                        f"on or before {month_paid.through_date.strftime('%d %b %Y')}. "
                        "Limited to symbols you currently hold."
                    ),
                )
            with paid_row1_b:
                st.metric(
                    net_label,
                    f"${month_paid.net_usd:,.2f}" if month_paid.net_usd is not None else "—",
                    f"{month_paid.payer_count} payment{'s' if month_paid.payer_count != 1 else ''}"
                    if month_paid.payer_count
                    else "None yet",
                    help=(
                        f"{term_help('net_dividend')} "
                        + (
                            "Estimated as gross minus 10% when the broker receipt has no withholding."
                            if month_paid.net_is_estimate
                            else "Taken from broker receipt net and withholding."
                        )
                    ),
                )
            with paid_row1_c:
                if month_paid.net_usd is not None and month_paid.gross_usd > 0:
                    tax = round(month_paid.gross_usd - month_paid.net_usd, 2)
                    tax_delta = "10%" if month_paid.net_is_estimate else None
                    st.metric(
                        tax_label,
                        f"${tax:,.2f}",
                        tax_delta,
                        help=(
                            f"{term_help('withholding_tax')} "
                            + (
                                f"Estimate for {month_paid.through_label}."
                                if month_paid.net_is_estimate
                                else f"Broker withholding for {month_paid.through_label}."
                            )
                        ),
                    )
                else:
                    st.metric(
                        "Tax (est.)",
                        "—",
                        help="Reload live data after dividend sync",
                    )
            st.divider()

        _, fx_loading = _prepare_fx_history()
        service = PortfolioDashboardService()
        deposits = service.list_deposits()
        holdings_snapshot = PortfolioDashboardService.holdings_from_rows(rows) if rows else None
        evolution = service.evolution_dataframe(deposits)
        metrics = service.build_metrics(deposits, holdings=holdings_snapshot, evolution=evolution)
        summary = metrics.deposits
        _describe_usd_history(evolution, loading=fx_loading)

        st.markdown("##### Capital & performance (USD)")
        row1_a, row1_b, row1_c = st.columns(3)
        with row1_a:
            st.metric("Total deposits", format_currency(metrics.total_deposits_usd, 0))
        with row1_b:
            st.metric(
                "Portfolio",
                format_currency(metrics.latest_portfolio_usd, 0),
                help=metrics.latest_portfolio_usd_label,
            )
        with row1_c:
            st.metric(
                "Gain",
                f"${metrics.gain_usd:+,.0f}" if metrics.gain_usd is not None else "—",
                f"{metrics.gain_usd_pct:+.1f}%" if metrics.gain_usd_pct is not None else None,
                help="Gain vs cumulative deposits",
            )

        row2_a, row2_b, row2_c = st.columns(3)
        with row2_a:
            st.metric(
                "CAGR",
                f"{metrics.cagr_pct:.1f}%" if metrics.cagr_pct is not None else "—",
                help="Compound annual growth on recorded portfolio value",
            )
        with row2_b:
            st.metric(
                "Avg deposit",
                format_currency(metrics.avg_monthly_deposit_usd, 0),
                help="Average monthly deposit",
            )
        with row2_c:
            st.metric(
                "MoM",
                f"{metrics.latest_mom_change_pct:+.1f}%"
                if metrics.latest_mom_change_pct is not None
                else "—",
                help="Last month portfolio change vs prior month",
            )

        if not compact:
            if holdings_snapshot:
                st.markdown("##### Current positions (USD)")
                h1, h2 = st.columns(2)
                h3, h4 = st.columns(2)
                with h1:
                    st.metric("Value", f"${holdings_snapshot.current_value_usd:,.0f}")
                with h2:
                    st.metric(
                        "Profit",
                        f"${holdings_snapshot.profit_usd:+,.0f}",
                        f"{holdings_snapshot.profit_pct:+.1f}%"
                        if holdings_snapshot.profit_pct is not None
                        else None,
                    )
                with h3:
                    st.metric(
                        "Annual income",
                        f"${holdings_snapshot.annual_dividend_income_usd:,.0f}",
                    )
                with h4:
                    st.metric(
                        "Dividends received",
                        f"${holdings_snapshot.lifetime_dividends_usd:,.0f}",
                    )
            elif rows:
                st.caption("Run **Refresh lists** in the sidebar for watchlists below.")

        if rows and preload and st.session_state.get("portfolio_analysis_ready"):
            st.divider()
            cls._render_attention_watchlist(rows, preload)

        st.markdown("##### Portfolio evolution (USD)")
        st.caption(
            "Green line = month-end stock value (journal shares × library month-end closes, "
            "in USD). Stored EUR snapshots use a dated reference or broker-implied exchange rate."
        )
        evolution_chart = service.create_evolution_chart(evolution=evolution)
        if evolution_chart:
            show_chart(
                evolution_chart,
                width="stretch",
                key="portfolio_dashboard_evolution",
            )

        flow_chart = service.create_monthly_flow_chart(evolution=evolution)
        if flow_chart:
            st.markdown("###### Monthly deposits & MoM change")
            show_chart(
                flow_chart,
                width="stretch",
                key="portfolio_dashboard_flow",
            )

        gain_chart = service.create_gain_chart(evolution=evolution)
        if gain_chart:
            st.markdown("###### Gain vs deposits by month")
            show_chart(
                gain_chart,
                width="stretch",
                key="portfolio_dashboard_gain",
            )

        if metrics.best_month_gain_pct is not None:
            st.caption(
                f"Best month (MoM): **{metrics.best_month_label}** "
                f"({metrics.best_month_gain_pct:+.1f}%) · "
                f"Tracking {summary.month_count} months "
                f"({metrics.months_since_start} calendar months)"
            )

        st.markdown("#### Monthly evolution")
        display = evolution.copy()
        if not display.empty:
            display = display.rename(
                columns={
                    "label": "Month",
                    "deposit_usd": "Deposit",
                    "portfolio_usd": "Portfolio",
                    "cumulative_deposits_usd": "Cumul. deposits",
                    "gain_vs_deposits_usd": "Gain",
                    "mom_change_usd_pct": "MoM %",
                }
            )
            show_cols = [
                "Month",
                "Deposit",
                "Portfolio",
                "Cumul. deposits",
                "Gain",
                "MoM %",
            ]
            st.dataframe(
                display[show_cols],
                width="stretch",
                hide_index=True,
                column_config={
                    "Deposit": st.column_config.NumberColumn(format="$%.2f"),
                    "Portfolio": st.column_config.NumberColumn(format="$%.2f"),
                    "Cumul. deposits": st.column_config.NumberColumn(format="$%.2f"),
                    "Gain": st.column_config.NumberColumn(format="$%+.2f"),
                    "MoM %": st.column_config.NumberColumn(format="%+.2f%%"),
                },
            )

    @classmethod
    def _render_benchmark_comparison(
        cls,
        deposits: list[MonthlyDeposit],
        evolution: pd.DataFrame | None = None,
    ) -> None:
        """Compare actual portfolio value with benchmarks funded by the same deposits."""
        st.markdown("##### Benchmark comparison (S&P 500 & SCHD)")
        st.caption(
            "Each benchmark invests the recorded monthly deposits at that month’s closing price. "
            "Month-end closing prices (Yahoo Finance), shown in USD. "
            "Portfolio value matches the Dashboard evolution chart."
        )

        portfolio_map: dict[str, float] = {}
        deposit_map: dict[str, float | None] = {}
        if evolution is not None and not evolution.empty:
            for _, row in evolution.iterrows():
                value = row.get("portfolio_usd")
                key = row.get("period_key")
                if key and value is not None and pd.notna(value):
                    portfolio_map[str(key)] = float(value)
                deposit = row.get("deposit_usd")
                if key:
                    deposit_map[str(key)] = (
                        float(deposit) if deposit is not None and pd.notna(deposit) else None
                    )

        benchmark_svc = PortfolioBenchmarkService()
        try:
            comparison_df = benchmark_svc.build_comparison_dataframe(
                deposits,
                portfolio_usd_by_period=portfolio_map,
                deposit_usd_by_period=deposit_map,
                fetch_remote=False,
            )
        except Exception as exc:
            st.warning(f"Could not load benchmark prices: {exc}")
            return

        if comparison_df.empty:
            st.info("No benchmark comparison data available.")
            return

        yearly_df = benchmark_svc.build_yearly_summary(comparison_df)

        if not comparison_df[["S&P 500 $", "SCHD $"]].notna().any().any():
            st.caption(
                "Benchmark values appear once prices and deposit amounts are available for funded months."
            )

        def latest_value(column: str) -> tuple[float | None, int | None, str]:
            priced = comparison_df[column].dropna()
            if priced.empty:
                return None, None, ""
            index = int(priced.index[-1])
            return float(priced.iloc[-1]), index, str(comparison_df.at[index, "Month"])

        portfolio_val, portfolio_index, portfolio_month = latest_value("Portfolio $")
        m1, m2, m3 = st.columns(3)
        m1.metric("Portfolio (actual)", format_currency(portfolio_val, 0), help=portfolio_month)
        for metric, label in ((m2, "S&P 500"), (m3, "SCHD")):
            value, index, month = latest_value(f"{label} $")
            delta = (
                value - portfolio_val
                if value is not None and portfolio_val is not None and index == portfolio_index
                else None
            )
            metric.metric(
                f"{label} (DCA)",
                format_currency(value, 0),
                f"${delta:+,.0f} vs portfolio" if delta is not None else None,
                delta_color="inverse" if delta is not None and delta > 0 else "normal",
                help=month,
            )

        focused = benchmark_svc.create_focused_comparison_chart(comparison_df)
        if focused:
            show_chart(
                focused,
                width="stretch",
                key="portfolio_sp500_schd_timeline",
            )

        if not yearly_df.empty:
            st.markdown("##### Annual balances and deposits")
            y_left, y_right = st.columns(2)
            with y_left:
                end_chart = benchmark_svc.create_yearly_end_values_chart(yearly_df)
                if end_chart:
                    show_chart(
                        end_chart,
                        width="stretch",
                        key="portfolio_yearly_eoy",
                    )
            with y_right:
                dist_chart = benchmark_svc.create_yearly_distribution_chart(yearly_df)
                if dist_chart:
                    show_chart(
                        dist_chart,
                        width="stretch",
                        key="portfolio_yearly_distribution",
                    )

            ret_chart = benchmark_svc.create_yearly_balance_change_chart(yearly_df)
            if ret_chart:
                show_chart(
                    ret_chart,
                    width="stretch",
                    key="portfolio_yearly_returns",
                )

            dep_chart = benchmark_svc.create_yearly_deposits_chart(yearly_df)
            if dep_chart:
                show_chart(
                    dep_chart,
                    width="stretch",
                    key="portfolio_yearly_deposits",
                )

            st.dataframe(
                yearly_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Deposits $": st.column_config.NumberColumn(format="$%.2f"),
                    "Portfolio (EOY) $": st.column_config.NumberColumn(format="$%.2f"),
                    "S&P 500 (EOY) $": st.column_config.NumberColumn(format="$%.2f"),
                    "SCHD (EOY) $": st.column_config.NumberColumn(format="$%.2f"),
                    "Portfolio YoY %": st.column_config.NumberColumn(format="%+.2f%%"),
                    "S&P 500 YoY %": st.column_config.NumberColumn(format="%+.2f%%"),
                    "SCHD YoY %": st.column_config.NumberColumn(format="%+.2f%%"),
                },
            )

        st.markdown("##### All benchmarks (monthly)")
        with st.expander("Dow Jones, Nasdaq & full monthly detail"):
            compare_chart = benchmark_svc.create_comparison_chart(comparison=comparison_df)
            if compare_chart:
                show_chart(
                    compare_chart,
                    width="stretch",
                    key="portfolio_benchmark_comparison",
                )
            display_cols = [
                "Month",
                "Deposit $",
                "Portfolio $",
                "S&P 500 $",
                "SCHD $",
                "Dow Jones $",
                "Nasdaq $",
            ]
            show = [column for column in display_cols if column in comparison_df.columns]
            st.dataframe(
                comparison_df[show],
                use_container_width=True,
                hide_index=True,
            )
            st.caption("Full detail (including cumulative shares)")
            st.dataframe(
                comparison_df[[col for col in comparison_df.columns if "€" not in col]],
                use_container_width=True,
                hide_index=True,
            )

        st.download_button(
            "Download monthly comparison CSV",
            comparison_df[[col for col in comparison_df.columns if "€" not in col]].to_csv(
                index=False
            ),
            "portfolio_benchmark_comparison.csv",
            "text/csv",
            key="portfolio_benchmark_csv",
        )
        if not yearly_df.empty:
            st.download_button(
                "Download yearly summary CSV",
                yearly_df.to_csv(index=False),
                "portfolio_benchmark_yearly.csv",
                "text/csv",
                key="portfolio_benchmark_yearly_csv",
            )

        cls._render_etf_best_practices()

    @classmethod
    def _render_etf_best_practices(cls) -> None:
        """Expandable ETF / index reference cards with best-practice notes."""
        from db.benchmark_store import BENCHMARK_ETF_SEED, BenchmarkPriceStore

        with st.expander("📘 Benchmark ETF reference & best practices"):
            st.caption(
                "Key facts and investment considerations for each index/ETF used "
                "in the comparison above."
            )
            # Try to load from DB; fall back to the embedded seed if DB unavailable.
            try:
                stored = BenchmarkPriceStore().get_all_etf_info()
            except Exception:
                stored = {}

            # Merge: DB rows override the seed so live edits surface immediately.
            info_map: dict[str, dict] = {}
            for sym, meta in BENCHMARK_ETF_SEED.items():
                info_map[sym] = dict(meta)
            for sym, meta in stored.items():
                info_map[sym.upper()] = meta

            for benchmark in BENCHMARKS:
                sym = benchmark.yfinance_symbol
                info = info_map.get(sym.upper())
                if not info:
                    continue
                display = info.get("display_name") or sym
                full_name = info.get("full_name") or ""
                description = info.get("description") or ""
                expense = info.get("expense_ratio_pct")
                category = info.get("category") or ""
                best = info.get("best_practices") or ""

                st.markdown(f"**{display}** — {full_name}")
                meta_parts = []
                if category:
                    meta_parts.append(f"Category: {category}")
                if expense is not None:
                    meta_parts.append(f"Expense ratio: {expense:.2f} %")
                else:
                    meta_parts.append("Expense ratio: N/A (index)")
                if meta_parts:
                    st.caption("  ·  ".join(meta_parts))
                if description:
                    st.write(description)
                if best:
                    st.markdown(best)
                st.divider()

    @classmethod
    def _render_purchase_journal_page(cls) -> None:
        """Chronological log of stock purchases and sells (including closed positions)."""
        service = PortfolioPurchaseJournalService()
        records = service.list_purchases()
        summary = service.summarize(records)

        st.markdown("##### Summary")
        st.caption(
            "Includes buy and sell rows from IBKR import and manual entries. "
            "Fully sold tickers stay in the journal even when removed from holdings."
        )

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.metric("Recorded transactions", summary.total_lots)
        with c2:
            st.metric("Tickers with trades", summary.symbols_with_buys)
        with c3:
            st.metric("First purchase", summary.first_purchase)
        with c4:
            st.metric("Last purchase", summary.last_purchase)

        missing = service.symbols_without_journal()
        if missing:
            st.info("No journal data (but in portfolio): " + ", ".join(missing))

        st.markdown("##### Trades by current holding")
        by_symbol = service.by_symbol_dataframe(records, include_closed=False)
        st.dataframe(
            by_symbol,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Shares": st.column_config.NumberColumn(format="%.4f"),
                "Avg price $": st.column_config.NumberColumn(format="$%.2f"),
                "DB avg cost $": st.column_config.NumberColumn(format="$%.2f"),
            },
        )
        st.markdown("##### Transaction history")
        chrono = service.chronological_dataframe(records)
        st.dataframe(
            chrono,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Price $": st.column_config.NumberColumn(format="$%.2f"),
                "Commission $": st.column_config.NumberColumn(format="$%.2f"),
                "Cost $": st.column_config.NumberColumn(format="$%.2f"),
                "Shares": st.column_config.NumberColumn(format="%+.4f"),
            },
        )
        st.download_button(
            "Download purchase journal CSV",
            chrono.to_csv(index=False),
            "purchase_journal.csv",
            "text/csv",
            key="purchase_journal_csv",
        )

        st.markdown("##### Acquisition split (estimated)")
        if service.uses_share_aware_lots(records):
            st.caption(
                "Share counts come from IBKR trades and opening-balance rows; "
                "values reflect recorded buy/sell prices."
            )
        else:
            st.caption(
                "Legacy rows without share counts are split evenly across journal lines; "
                "values scale to portfolio acquisition cost."
            )
        split_df = service.acquisition_split_dataframe(records)
        if not split_df.empty:
            total_val = split_df["Journal value $"].sum()
            total_lots = split_df["# Purchases"].sum()
            s1, s2, s3 = st.columns(3)
            s1.metric("Total value (journal)", f"${total_val:,.0f}")
            s2.metric("Total transactions", int(total_lots))
            s3.metric("Tickers", len(split_df))

            t_left, t_right = st.columns(2)
            with t_left:
                treemap = service.create_acquisition_value_treemap(records)
                if treemap:
                    show_chart(
                        treemap,
                        width="stretch",
                        key="purchase_journal_treemap",
                    )
            with t_right:
                lots_pie = service.create_lots_count_pie(records)
                if lots_pie:
                    show_chart(
                        lots_pie,
                        width="stretch",
                        key="purchase_journal_lots_pie",
                    )

            dual = service.create_dual_split_bar(records)
            if dual:
                show_chart(dual, width="stretch", key="purchase_journal_dual_bar")

            bubble = service.create_value_vs_lots_chart(records)
            if bubble:
                show_chart(bubble, width="stretch", key="purchase_journal_bubble")

            st.dataframe(
                split_df,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Shares": st.column_config.NumberColumn(format="%.0f"),
                    "Journal value $": st.column_config.NumberColumn(format="$%.2f"),
                    "DB value $": st.column_config.NumberColumn(format="$%.2f"),
                    "% of value": st.column_config.NumberColumn(format="%.2f%%"),
                    "% of trades": st.column_config.NumberColumn(format="%.2f%%"),
                },
            )

            with st.expander("Per-transaction detail (estimated shares & value)"):
                st.dataframe(
                    service.lot_estimates_dataframe(records, include_closed=True),
                    use_container_width=True,
                    hide_index=True,
                )

        with st.expander("Timeline & price charts", expanded=False):
            timeline = service.create_timeline_chart(records)
            if timeline:
                show_chart(timeline, width="stretch", key="purchase_journal_timeline")
            left, right = st.columns(2)
            with left:
                yearly = service.create_yearly_activity_chart(records)
                if yearly:
                    show_chart(yearly, width="stretch", key="purchase_journal_yearly")
            with right:
                price_chart = service.create_price_scatter_by_symbol(records)
                if price_chart:
                    show_chart(price_chart, width="stretch", key="purchase_journal_prices")

    @classmethod
    def _render_dividend_growth_page(cls) -> None:
        """Annual dividend per share and growth since 2021 for all holdings."""
        from auth.user_context import current_user_id, resolve_portfolio_db_path
        from ui.user_guidance import mark_upcoming_dividends_viewed
        from utils.portfolio_db import compute_portfolio_db_fingerprint

        mark_upcoming_dividends_viewed()
        try:
            db_path = resolve_portfolio_db_path()
            fingerprint = compute_portfolio_db_fingerprint(db_path)
            growth_data = _load_dividend_growth((db_path, current_user_id(), fingerprint))
        except Exception as exc:
            st.warning(f"Could not load dividend history: {exc}")
            return

        service = PortfolioDividendGrowthService()

        st.markdown(f"##### Overview (since {SINCE_YEAR})")
        st.caption(
            "Annual dividend per share from analysed stocks. "
            "Green heatmap cells = higher DPS vs prior years. "
            "Current year is projected (est.) for fair comparison with complete years."
        )

        if not growth_data:
            st.info(
                "No dividend history in the database for current positions. "
                "Run `python ingest_data.py --backfill-history` or **Backfill thin history** in the admin console."
            )
            return

        with_growth = sum(1 for item in growth_data if item.growth_years > 0)
        avg_cagr = [
            item.cagr_since_start for item in growth_data if item.cagr_since_start is not None
        ]
        m1, m2, m3, m4 = st.columns(4)
        with m1:
            st.metric("Symbols with history", len(growth_data))
        with m2:
            st.metric("With recent growth", with_growth)
        with m3:
            st.metric(
                "Avg CAGR %",
                f"{sum(avg_cagr) / len(avg_cagr):.1f}%" if avg_cagr else "—",
            )
        with m4:
            cash_latest = service.portfolio_cash_by_year(growth_data)
            latest_cash = (
                float(cash_latest.iloc[-1]["Est. dividends $"]) if not cash_latest.empty else 0
            )
            st.metric(
                f"Cash {cash_latest.iloc[-1]['Year'] if not cash_latest.empty else '—'}",
                f"${latest_cash:,.0f}",
            )

        portfolio_cash = service.create_portfolio_cash_chart(growth_data)
        if portfolio_cash:
            show_chart(
                portfolio_cash,
                width="stretch",
                key="dividend_growth_portfolio_cash",
            )

        heatmap = service.create_annual_heatmap(growth_data)
        if heatmap:
            show_chart(
                heatmap,
                width="stretch",
                key="dividend_growth_heatmap",
            )

        yoy_heat = service.create_yoy_heatmap(growth_data)
        if yoy_heat:
            show_chart(
                yoy_heat,
                width="stretch",
                key="dividend_growth_yoy",
            )

        tickers = sorted(item.symbol for item in growth_data)
        selected = st.multiselect(
            "Select tickers for line chart",
            tickers,
            default=tickers[:12],
            key="dividend_growth_ticker_filter",
        )
        filtered = [item for item in growth_data if item.symbol in selected]
        if filtered:
            lines = service.create_growth_lines_chart(filtered, max_lines=len(filtered))
            if lines:
                show_chart(
                    lines,
                    width="stretch",
                    key="dividend_growth_lines",
                )

        st.markdown("##### Annual dividend / share (table)")
        matrix = service.annual_matrix_dataframe(growth_data)
        year_cols = [
            column
            for column in matrix.columns
            if column not in {"Ticker", "Company", "Growth years", "CAGR %"}
        ]
        st.dataframe(
            matrix,
            use_container_width=True,
            hide_index=True,
            column_config={
                **{year: st.column_config.NumberColumn(format="$%.4f") for year in year_cols},
                "CAGR %": st.column_config.NumberColumn(format="%+.2f%%"),
            },
        )

        with st.expander("YoY growth (%) — by ticker"):
            st.dataframe(
                service.yoy_growth_matrix(growth_data),
                use_container_width=True,
                hide_index=True,
            )

        st.download_button(
            "Download dividend growth CSV",
            matrix.to_csv(index=False),
            "portfolio_dividend_growth.csv",
            "text/csv",
            key="dividend_growth_csv",
        )

    @classmethod
    def _render_dividends_tab(
        cls,
        rows: list[PortfolioDetailRow] | None = None,
        preload: PortfolioAnalysisPreload | None = None,
    ) -> None:
        """Monthly dividend calendar plus net cash received (after tax)."""
        from services.dividend_terminology import term_help
        from services.portfolio_dividend_cash import ensure_dividend_cash_materialized
        from ui.beta_disclaimer import render_research_disclaimer
        from ui.beta_feedback import render_beta_feedback
        from ui.user_guidance import (
            mark_dividend_dashboard_viewed,
            portfolio_has_dividend_transactions,
            render_actionable_empty_state,
            render_dividend_terms_help,
        )

        mark_dividend_dashboard_viewed()

        if ensure_dividend_cash_materialized():
            st.info(
                "Syncing dividend receipts from your holdings in the background. "
                "Refresh in a few seconds if totals still show $0.",
                icon="⏳",
            )

        if rows:
            from services.portfolio_month_dividends import cached_current_month_paid_dividends
            from ui.portfolio_summary import render_dividend_focus_block

            month_paid = cached_current_month_paid_dividends(rows=rows, preload=preload)
            render_dividend_focus_block(rows, month_paid=month_paid)
            st.caption(
                f"**Received** — {term_help('received_dividend')} "
                f"**Estimated** — {term_help('estimated_dividend')} "
                "These stay separate and are never combined into one unlabeled total."
            )
            render_dividend_terms_help(expanded=False)
            st.divider()

        if not portfolio_has_dividend_transactions():
            render_actionable_empty_state(
                title="No received dividends found",
                description=(
                    "Dividend history is calculated from broker cash transactions, "
                    "not from current holdings alone."
                ),
                icon="💸",
                primary_action_label="Import dividend transactions",
                primary_action_route="manage:import",
                secondary_action_label="How dividends are calculated",
                secondary_action_route="help:dividends",
                key_prefix="empty_div_history",
            )

        if rows and preload:
            st.markdown("##### Monthly dividend calendar")
            st.caption(
                "Highlights **upcoming** ex-dates and payments vs **paid** cash — "
                "notifications only, not risk severity."
            )
            cls._render_monthly_dividend_exposure(rows, preload)
            st.divider()
        st.markdown("##### Dividend income history")
        cls._render_dividend_income_page(rows=rows, preload=preload)
        st.divider()
        render_research_disclaimer(compact=True)
        render_beta_feedback(page="Dividend income", key_suffix="dividend_income")

    @classmethod
    def _render_dividend_income_page(
        cls,
        *,
        rows: list[PortfolioDetailRow] | None = None,
        preload: PortfolioAnalysisPreload | None = None,
    ) -> None:
        """Net dividend cash received (after withholding tax)."""
        from services.portfolio_context import create_portfolio_context

        ctx = create_portfolio_context()
        service = PortfolioDividendIncomeService(store=ctx.dividends)
        holdings = ctx.portfolio.list_open_holdings()
        records = service.list_dividends_for_display(holdings=holdings, preload=preload)
        summary = service.summarize(records, rows=rows)

        receipt_months = len(ctx.receipts.monthly_gross_totals(through=datetime.now().date()))
        if records and receipt_months:
            st.caption(
                f"Showing **{len(records)}** monthly totals "
                f"({receipt_months} from imported/synced dividend receipts)."
            )

        if rows and preload:
            cls._render_missing_dividend_sources(rows, preload)
        pivot = service.pivot_net_dataframe(records)
        yearly = service.yearly_summary(records)
        detail = service.detail_dataframe(records)

        st.caption(
            "Broker receipts use recorded gross and net amounts. Months without broker "
            "receipts can include estimates from market history or stored monthly totals."
        )

        c1, c2, c3, c4, c5, c6 = st.columns(6)
        with c1:
            st.metric("Total gross", f"${summary.total_gross_usd:,.2f}")
        with c2:
            st.metric("Total net", f"${summary.total_net_usd:,.2f}")
        with c3:
            st.metric("Total tax", f"${summary.total_tax_usd:,.2f}")
        with c4:
            st.metric(f"YTD {summary.ytd_year} net", f"${summary.ytd_net_usd:,.2f}")
        with c5:
            st.metric(
                "Best year",
                f"${summary.best_year_net:,.0f}",
                str(summary.best_year),
            )
        with c6:
            st.metric(
                "Est. avg / month" if rows else "Avg / month",
                f"${summary.avg_monthly_net:,.2f}",
                help="Forward estimate from current holdings."
                if rows
                else "Average across recorded months.",
            )

        chart_left, chart_right = st.columns(2)
        with chart_left:
            yearly_chart = service.create_yearly_bar_chart(records)
            if yearly_chart:
                show_chart(
                    yearly_chart,
                    width="stretch",
                    key="dividend_income_yearly",
                )
        with chart_right:
            cumulative = service.create_cumulative_chart(records)
            if cumulative:
                show_chart(
                    cumulative,
                    width="stretch",
                    key="dividend_income_cumulative",
                )

        monthly_chart = service.create_monthly_by_year_chart(records)
        if monthly_chart:
            show_chart(
                monthly_chart,
                width="stretch",
                key="dividend_income_monthly_years",
            )

        heatmap = service.create_heatmap_chart(records)
        if heatmap:
            show_chart(
                heatmap,
                width="stretch",
                key="motion_dividend_heatmap",
                title="Net dividend heatmap",
                subtitle="Month × year net cash after withholding — darker tiles mean higher income.",
            )

        st.markdown("#### Gross dividends — quarterly pivot")
        from services.portfolio_dividend_quarters import (
            pivot_quarterly_gross_dataframe,
            quarterly_gross_from_monthly_records,
            quarterly_gross_from_receipt_store,
        )

        receipt_quarters = quarterly_gross_from_receipt_store(ctx.receipts)
        monthly_quarters = quarterly_gross_from_monthly_records(records)
        quarter_pivot = pivot_quarterly_gross_dataframe(receipt_quarters or monthly_quarters)
        if not quarter_pivot.empty:
            q_year_cols = [column for column in quarter_pivot.columns if column != "Quarter"]
            st.dataframe(
                quarter_pivot,
                use_container_width=True,
                hide_index=True,
                column_config={
                    col: st.column_config.NumberColumn(format="$%.2f") for col in q_year_cols
                },
            )
            st.caption(
                "Quarter totals are the imported receipts. A 2022–2026 owner checklist "
                "exists for offline validation only. It is not a statement shipped with the app, "
                "and an empty quarter is left blank rather than shown as a reported zero."
            )

        st.markdown("#### Net dividends — annual pivot")
        year_cols = [column for column in pivot.columns if column != "Month"]
        st.dataframe(
            pivot,
            use_container_width=True,
            hide_index=True,
            column_config={col: st.column_config.NumberColumn(format="$%.2f") for col in year_cols},
        )

        st.markdown("#### Yearly summary")
        st.dataframe(
            yearly,
            use_container_width=True,
            hide_index=True,
            column_config={
                "Net $": st.column_config.NumberColumn(format="$%.2f"),
                "Gross $": st.column_config.NumberColumn(format="$%.2f"),
                "Tax withheld $": st.column_config.NumberColumn(format="$%.2f"),
                "Tax %": st.column_config.NumberColumn(format="%.0f%%"),
            },
        )

        with st.expander("Monthly detail (net, gross, tax)"):
            st.dataframe(
                detail,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Net $": st.column_config.NumberColumn(format="$%.2f"),
                    "Gross $": st.column_config.NumberColumn(format="$%.2f"),
                    "Tax withheld $": st.column_config.NumberColumn(format="$%.2f"),
                    "Tax %": st.column_config.NumberColumn(format="%.0f%%"),
                },
            )

        st.download_button(
            "Download dividend income CSV",
            detail.to_csv(index=False),
            "dividend_income_monthly.csv",
            "text/csv",
            key="dividend_income_csv",
        )

    @classmethod
    def _render_deposits_page(cls) -> None:
        """Show saved history and start any needed refreshes off the UI thread."""
        from services.deferred_startup import (
            JOB_IBKR_IMPORT,
            _job_running,
            schedule_deposits_history,
        )
        from services.fx_rate_service import load_eur_usd_market_series

        dashboard = PortfolioDashboardService()
        deposits = dashboard.list_deposits()
        if not deposits:
            st.info(
                "No monthly deposits are stored for this account. "
                "Import an IBKR statement that includes Deposits & Withdrawals, "
                "or add a month under Manage portfolio → Monthly evolution."
            )
            return

        load_eur_usd_market_series()
        request = (
            date.today(),
            tuple(
                (deposit.period_key, deposit.deposit_eur, deposit.deposit_usd)
                for deposit in deposits
                if deposit.deposit_eur or deposit.deposit_usd
            ),
        )
        refreshing = any(job.status in ("queued", "running") for job in _deposit_history_jobs())
        refresh = st.button(
            "Refresh portfolio & benchmark prices",
            key="benchmark_refresh_btn",
            disabled=refreshing or _job_running(JOB_IBKR_IMPORT),
        )
        if (
            refresh or st.session_state.get("_deposits_history_request") != request
        ) and schedule_deposits_history(force=refresh):
            st.session_state["_deposits_history_request"] = request

        if any(job.status in ("queued", "running") for job in _deposit_history_jobs()):
            cls._poll_deposits_history()
        else:
            cls._render_saved_deposits(dashboard, deposits)

    @classmethod
    @st.fragment(run_every=timedelta(seconds=3))
    def _poll_deposits_history(cls) -> None:
        from services.deferred_startup import apply_background_results

        if not any(job.status in ("queued", "running") for job in _deposit_history_jobs()):
            apply_background_results()
            st.rerun()
        dashboard = PortfolioDashboardService()
        deposits = dashboard.list_deposits()
        if deposits:
            cls._render_saved_deposits(dashboard, deposits)

    @classmethod
    def _render_saved_deposits(
        cls, dashboard: PortfolioDashboardService, deposits: list[MonthlyDeposit]
    ) -> None:
        from services.deferred_startup import JOB_FX_HISTORY

        st.markdown("##### Account deposits & portfolio value")
        st.caption("Saved deposits and month-end portfolio values.")

        fx_loading = False
        _render_fx_progress_rows()
        for job in _deposit_history_jobs():
            active = job.status in ("queued", "running")
            if job.kind == JOB_FX_HISTORY:
                fx_loading = active
            elif active:
                st.progress(job.progress, text=f"{job.label} — {job.message}")
            elif job.status == "error":
                st.warning(f"{job.label}: {job.error or 'Refresh failed.'}")
            elif job.status == "done":
                st.caption(job.message)

        evolution = dashboard.evolution_dataframe(deposits, use_computed_portfolio=False)
        metrics = dashboard.build_metrics(deposits, evolution=evolution)
        summary = metrics.deposits
        _describe_usd_history(evolution, loading=fx_loading)
        missing_usd = bool(
            evolution["deposit_usd"].isna().any()
            or (evolution["portfolio_eur"].notna() & evolution["portfolio_usd"].isna()).any()
        )

        col1, col2, col3, col4, col5 = st.columns(5)
        with col1:
            if metrics.total_deposits_usd is None:
                st.metric("Total deposits (EUR)", f"€{summary.total_deposits_eur:,.2f}")
            else:
                st.metric("Total deposits", format_currency(metrics.total_deposits_usd))
        with col2:
            st.metric("Deposit months", summary.month_count)
        with col3:
            if metrics.latest_portfolio_usd is None and summary.latest_portfolio_eur > 0:
                st.metric(
                    "Portfolio €",
                    f"€{summary.latest_portfolio_eur:,.2f}",
                    help=summary.latest_label,
                )
            else:
                st.metric(
                    "Portfolio $",
                    format_currency(metrics.latest_portfolio_usd),
                    help=f"Latest value: {metrics.latest_portfolio_usd_label}",
                )
        with col4:
            st.metric(
                "Gain vs deposits",
                f"${metrics.gain_usd:+,.2f}" if metrics.gain_usd is not None else "—",
                f"{metrics.gain_usd_pct:+.1f}%" if metrics.gain_usd_pct is not None else None,
            )
        with col5:
            st.metric("Currency", "USD / EUR" if missing_usd else "USD")

        evolution_chart = dashboard.create_evolution_chart(evolution=evolution)
        if evolution_chart:
            show_chart(evolution_chart, width="stretch", key="portfolio_deposits_timeline")

        flow_chart = dashboard.create_monthly_flow_chart(evolution=evolution)
        if flow_chart:
            st.markdown("###### Monthly deposits & MoM change")
            show_chart(flow_chart, width="stretch", key="portfolio_deposits_flow")

        st.markdown("##### Monthly detail table")
        if not evolution.empty:
            display = evolution[
                [
                    "label",
                    "deposit_usd",
                    "portfolio_usd",
                    "cumulative_deposits_usd",
                    "gain_vs_deposits_usd",
                    *(["deposit_eur", "portfolio_eur"] if missing_usd else []),
                ]
            ].copy()
            display = display.rename(
                columns={
                    "label": "Month",
                    "deposit_usd": "Deposit $",
                    "portfolio_usd": "Portfolio $",
                    "cumulative_deposits_usd": "Cumul. deposits $",
                    "gain_vs_deposits_usd": "Gain vs deposits $",
                    "deposit_eur": "Deposit €",
                    "portfolio_eur": "Portfolio €",
                }
            )
            st.dataframe(
                display,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Deposit $": st.column_config.NumberColumn(format="$%.2f"),
                    "Portfolio $": st.column_config.NumberColumn(format="$%.2f"),
                    "Cumul. deposits $": st.column_config.NumberColumn(format="$%.2f"),
                    "Gain vs deposits $": st.column_config.NumberColumn(format="$%.2f"),
                    "Deposit €": st.column_config.NumberColumn(format="€%.2f"),
                    "Portfolio €": st.column_config.NumberColumn(format="€%.2f"),
                },
            )
            st.download_button(
                "Download deposits CSV",
                display.to_csv(index=False),
                "portfolio_deposits.csv",
                "text/csv",
                key="portfolio_deposits_csv",
            )

        st.divider()
        cls._render_benchmark_comparison(deposits, evolution)

    @classmethod
    def _render_holding_drilldown(
        cls,
        symbol: str,
        row: PortfolioDetailRow,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
        nav_tickers: list[str],
    ) -> None:
        """Inline purchase journal and dividend cash history for one holding."""
        from services.portfolio_context import create_portfolio_context
        from services.portfolio_dividend_resolve import load_resolved_portfolio_documents

        ctx = create_portfolio_context()
        detail_svc = ctx.detail
        sym = symbol.upper()
        resolved, dividend_statuses = load_resolved_portfolio_documents(
            [sym],
            documents=preload.vector_docs or None,
            stock_data=preload.stock_data,
        )
        document = resolved.get(sym)
        holding = ctx.portfolio.get_holding(symbol)
        tracking_since = holding.dividend_tracking_since if holding is not None else None
        summary = detail_svc.summarize(
            symbol,
            document,
            current_shares=row.shares,
            tracking_since=tracking_since,
        )

        st.caption(f"**{symbol}** — {row.company}")

        from ui.analysis_evidence import render_analysis_evidence

        render_analysis_evidence(
            symbol,
            data=preload.stock_data.get(symbol),
            vector_doc=document,
            yield_channel_data=preload.yield_channels.get(symbol),
            portfolio_prices_at=st.session_state.get("portfolio_details_time"),
            expanded=False,
        )

        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Journal trades", summary.purchase_count)
        m2.metric("Est. cost (journal)", f"${summary.total_estimated_cost_usd:,.2f}")
        m3.metric("Dividend payments", summary.dividend_payment_count)
        m4.metric("Est. dividends received", f"${summary.total_dividend_cash_usd:,.2f}")

        if summary.uses_journal_shares:
            st.caption(
                "Buy and sell lots from the purchase journal drive share counts over time. "
                "Dividend cash = $/share × shares held on each ex-date."
            )
        else:
            st.caption(
                "No purchase journal for this ticker — dividend cash uses current "
                f"share count ({row.shares:.0f}) for all historical payments."
            )

        buy_col, div_col = st.columns(2)
        purchases_df = detail_svc.purchases_dataframe(symbol)
        dividends_df = detail_svc.dividends_dataframe(
            symbol,
            document,
            current_shares=row.shares,
            tracking_since=tracking_since,
        )

        with buy_col:
            st.markdown("**Buy / sell history (journal)**")
            if purchases_df.empty:
                st.info("No journal entries for this ticker.")
            else:
                st.dataframe(
                    purchases_df,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "Price $": st.column_config.NumberColumn(format="$%.2f"),
                        "Shares": st.column_config.NumberColumn(format="%+.4f"),
                        "Cost $": st.column_config.NumberColumn(format="$%.2f"),
                        "Cumulative shares": st.column_config.NumberColumn(format="%.4f"),
                    },
                )

        with div_col:
            st.markdown("**Dividends received (import / sync)**")
            if dividends_df.empty:
                stored_count = len(detail_svc.stored_dividend_history(symbol))
                status_msg = row.dividend_data_warning
                if not status_msg and row.has_dividend_income:
                    status = dividend_statuses.get(sym)
                    status_msg = status.missing_message if status else None
                if stored_count == 0 and not status_msg:
                    st.info(
                        "No dividend payments imported for this ticker yet. "
                        "Paid cash from IBKR/broker import appears here; "
                        "market-library history is used for upcoming payments only.",
                        icon="ℹ️",
                    )
                elif status_msg and "annual dividend estimate" in status_msg.lower():
                    st.info(status_msg, icon="ℹ️")
                elif status_msg:
                    st.warning(
                        f"{status_msg} Imported broker payments are shown when available.",
                        icon="⚠️",
                    )
                else:
                    st.info(
                        "No imported dividend payments for this ticker. "
                        "Use **Import IBKR** or **Sync dividends** to load paid cash.",
                        icon="ℹ️",
                    )
            else:
                st.dataframe(
                    dividends_df,
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "$/share": st.column_config.NumberColumn(format="$%.4f"),
                        "Shares held": st.column_config.NumberColumn(format="%.4f"),
                        "Cash $": st.column_config.NumberColumn(format="$%.2f"),
                        "Ex-date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                        "Pay date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                    },
                )

        cls._render_portfolio_holding_comparison(symbol, row, rows, preload, nav_tickers)

        action_left, action_right = st.columns([1, 3])
        with action_left:
            if st.button(
                "Open full-page analysis",
                type="secondary",
                key=f"holding_drill_open_{symbol}",
                use_container_width=True,
            ):
                _set_holding_selection(symbol, nav_tickers=nav_tickers)

    @classmethod
    def _render_holdings_overview(
        cls,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
        loaded_at: datetime,
    ) -> None:
        _ensure_yield_preload_if_needed()
        preload = _preload_from_session()
        ready = st.session_state.get("portfolio_analysis_ready", False)
        chart_count = len(preload.yield_channels)
        st.caption(
            f"Loaded {loaded_at.strftime('%Y-%m-%d %H:%M')} · "
            f"{chart_count} yield channels" + (" · ready" if ready else "")
        )

        from ui.analysis_evidence import render_portfolio_session_evidence

        render_portfolio_session_evidence(
            loaded_at=loaded_at,
            holding_count=len(rows),
            charts_ready=chart_count,
            library_ready=len(preload.vector_docs),
            expanded=False,
        )

        df = cls._rows_to_dataframe(rows, preload)
        from services.portfolio_holdings_summary import sort_positions_worst_first

        order = {row.ticker: index for index, row in enumerate(sort_positions_worst_first(rows))}
        df["_sort"] = df["Ticker"].map(lambda ticker: order.get(ticker, 999))
        df = df.sort_values("_sort").drop(columns=["_sort"])

        # Show a stale-price notice if any holdings are pending a live-price refresh.
        stale_tickers = [row.ticker for row in rows if getattr(row, "price_stale", False)]
        thin_tickers = [row.ticker for row in rows if row.yield_history_thin]
        missing_div_tickers = [
            row.ticker for row in rows if "No dividend history found" in row.dividend_data_warning
        ]
        metadata_div_tickers = [
            row.ticker
            for row in rows
            if "annual dividend estimate" in row.dividend_data_warning.lower()
        ]
        if stale_tickers:
            st.info(
                f"⏳ Prices for **{', '.join(stale_tickers[:6])}"
                + ("…" if len(stale_tickers) > 6 else "")
                + "** are being refreshed in the background.",
                icon="⏳",
            )
        if thin_tickers:
            st.warning(
                f"📉 **{', '.join(thin_tickers[:6])}"
                + ("…" if len(thin_tickers) > 6 else "")
                + "** lack sufficient price/dividend history for yield charts. "
                "A backfill job has been scheduled.",
                icon="📉",
            )
        if missing_div_tickers:
            st.warning(
                f"⚠️ **{', '.join(missing_div_tickers[:6])}"
                + ("…" if len(missing_div_tickers) > 6 else "")
                + "** have no dividend history in exposed sources "
                "(market library, Postgres, CSV, Nasdaq, Yahoo).",
                icon="⚠️",
            )
        if metadata_div_tickers:
            st.info(
                f"ℹ️ **{', '.join(metadata_div_tickers[:6])}"
                + ("…" if len(metadata_div_tickers) > 6 else "")
                + "** use metadata-only dividend estimates (no payment history).",
                icon="ℹ️",
            )

        filtered = cls._render_filters(df)
        filtered_tickers = filtered["Ticker"].tolist()
        st.session_state["portfolio_nav_tickers"] = filtered_tickers

        st.markdown("##### Positions table")
        st.caption(
            "Worst performers first · select a row to load holding detail below, "
            "or use **Holding detail** for full dividend analysis. "
            "Red = loss · green = gain."
        )
        from services.portfolio_position_table import style_holdings_detail_dataframe

        display_df = style_holdings_detail_dataframe(filtered)
        table_selection = st.dataframe(
            display_df,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="portfolio_holdings_table",
            column_config={
                "Company": st.column_config.TextColumn(
                    help="Select a row to update the holding detail panel below."
                ),
                "Ticker": st.column_config.TextColumn(
                    help="Select a row to update the holding detail panel below."
                ),
                "P/E Ratio": st.column_config.NumberColumn(format="%.2f"),
                "Shares": st.column_config.NumberColumn(format="%.0f"),
                "Current Price": st.column_config.NumberColumn(format="$%.2f"),
                "Current Value": st.column_config.NumberColumn(format="$%.2f"),
                "Avg Cost/Share": st.column_config.NumberColumn(format="$%.2f"),
                "Acquisition Value": st.column_config.NumberColumn(format="$%.2f"),
                "Profit": st.column_config.NumberColumn(format="$%.2f"),
                "Profit %": st.column_config.NumberColumn(format="%.2f%%"),
                "Est. Avg Price": st.column_config.NumberColumn(format="$%.2f"),
                "Medium Price Last 365 Days": st.column_config.NumberColumn(format="$%.2f"),
                "180 Day Price": st.column_config.NumberColumn(format="$%.2f"),
                "365 Day Price": st.column_config.NumberColumn(format="$%.2f"),
                "180": st.column_config.NumberColumn(format="%+.1f%%"),
                "365 Day %": st.column_config.NumberColumn(format="%+.1f%%"),
                "Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                "Div Yield %": st.column_config.NumberColumn(format="%.2f%%"),
                "Div/Share": st.column_config.NumberColumn(format="$%.3f"),
                "Income/Year": st.column_config.NumberColumn(format="$%.2f"),
                "Div Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                "Income Weight %": st.column_config.NumberColumn(format="%.2f%%"),
                "Div Paid": st.column_config.NumberColumn(format="$%.2f"),
                "Growth Years": st.column_config.NumberColumn(format="%d"),
                "Commission": st.column_config.NumberColumn(format="$%.2f"),
                "% of Total Acquisitions": st.column_config.NumberColumn(format="%.2f%%"),
                "P/FCF": st.column_config.NumberColumn(format="%.2f"),
                "Ex Dividend Date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                "Dividend Pay Date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                "Status": st.column_config.TextColumn(
                    help="⏳ = price refresh pending · 📉 = thin history · ✓ = all good",
                ),
            },
        )

        selected_rows = getattr(getattr(table_selection, "selection", None), "rows", None)
        if selected_rows:
            st.session_state["portfolio_holdings_drill_ticker"] = filtered.iloc[selected_rows[0]][
                "Ticker"
            ]

        if filtered_tickers:
            if st.session_state.get("portfolio_holdings_drill_ticker") not in filtered_tickers:
                st.session_state["portfolio_holdings_drill_ticker"] = filtered_tickers[0]

            drill_ticker = st.selectbox(
                "Holding detail",
                filtered_tickers,
                format_func=lambda symbol: cls._label_for_symbol(rows, symbol),
                key="portfolio_holdings_drill_ticker",
                help="All journal purchases and estimated dividend cash for this position.",
            )
            drill_row = next(row for row in rows if row.ticker == drill_ticker)
            st.divider()
            st.markdown("##### Holding detail")
            cls._render_holding_drilldown(drill_ticker, drill_row, rows, preload, filtered_tickers)

        st.caption(f"Showing {len(filtered)} of {len(df)} positions")

        export_df = filtered.drop(columns=["Data Source"], errors="ignore")
        st.download_button(
            "Download CSV",
            export_df.to_csv(index=False),
            f"portfolio_details_{loaded_at.strftime('%Y%m%d')}.csv",
            "text/csv",
            key="portfolio_holdings_csv",
        )

        st.divider()
        cls._render_zone_overview(rows, preload, filtered_tickers)
        st.divider()
        cls._render_allocations(rows, key_prefix="holdings")

    @classmethod
    def _render_portfolio_section(cls, section: str) -> None:
        """Render one portfolio workspace section."""
        rows_loaded = st.session_state.get("portfolio_details_rows")
        portfolio_preload = _preload_from_session() if rows_loaded else None

        if section == "dashboard":
            cls._render_dashboard_page(
                rows_loaded,
                preload=portfolio_preload,
                compact=True,
            )
        elif section == "holdings":
            if not rows_loaded:
                from services.portfolio_session import user_has_holdings_in_db

                if user_has_holdings_in_db():
                    from ui.portfolio_load_prompt import render_portfolio_load_prompt

                    render_portfolio_load_prompt(key_prefix="holdings")
                else:
                    st.info("Add holdings under **Manage portfolio** to see positions here.")
                return
            rows = st.session_state["portfolio_details_rows"]
            loaded_at = st.session_state["portfolio_details_time"]
            cls._render_holdings_overview(
                rows,
                portfolio_preload or _preload_from_session(),
                loaded_at,
            )
        elif section == "dividends":
            cls._render_dividends_tab(rows_loaded, preload=portfolio_preload)
        elif section == "dividend_growth":
            cls._render_tab_header("dividend_growth", show_refresh=True)
            cls._render_dividend_growth_page()
        elif section == "journal":
            cls._render_tab_header("journal", show_refresh=True)
            cls._render_purchase_journal_page()
        elif section == "deposits":
            cls._render_tab_header("deposits")
            cls._render_deposits_page()
        elif section == "research_screen":
            from ui.research_screen_panel import render_research_screen

            render_research_screen()

    @classmethod
    def render(cls) -> None:
        from ui.portfolio_home import (
            render_empty_home,
            render_portfolio_home_header,
            render_portfolio_workspace_nav,
        )

        if st.session_state.get("portfolio_view_mode") == PORTFOLIO_VIEW_HOLDING:
            research_mode = bool(st.session_state.get("portfolio_research_mode"))
            if research_mode:
                rows = st.session_state.get("portfolio_details_rows") or []
                cls._render_holding_focus(rows, _preload_from_session())
                return
            if not portfolio_data_ready():
                st.session_state["portfolio_view_mode"] = PORTFOLIO_VIEW_OVERVIEW
                render_empty_home()
                return
            if "portfolio_details_rows" not in st.session_state:
                st.info("Use **Reload live data** in the sidebar.")
                return
            cls._render_holding_focus(
                st.session_state["portfolio_details_rows"],
                _preload_from_session(),
            )
            return

        rows_loaded = st.session_state.get("portfolio_details_rows")
        section_key = current_portfolio_section_key()
        if section_key == "dashboard":
            if not render_portfolio_home_header(rows_loaded):
                return
        else:
            render_portfolio_workspace_nav()
            rows_loaded = st.session_state.get("portfolio_details_rows")
            section_ready = portfolio_section_ready(section_key) or (
                portfolio_data_ready() and rows_loaded
            )
            if not section_ready:
                from services.portfolio_session import user_has_holdings_in_db

                st.divider()
                if user_has_holdings_in_db():
                    from ui.portfolio_load_prompt import render_portfolio_load_prompt

                    render_portfolio_load_prompt(key_prefix=f"section_{section_key}")
                else:
                    render_empty_home()
                return

        render_portfolio_status_line()
        cls._render_portfolio_section(section_key)
