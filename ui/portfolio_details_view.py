"""
Portfolio details page for the Streamlit application.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd
import streamlit as st

from data_ingestion.deposits_store import MonthlyDeposit
from data_ingestion.providers.dividend_calendars import MARKET_DIVIDEND_SOURCES
from models.stock import StockData
from services.dividend_timing import classify_dividend_timing
from services.portfolio_allocation_service import PortfolioAllocationService, unpriced_tickers
from services.portfolio_analysis_preload import PortfolioAnalysisPreload
from services.portfolio_benchmark_service import BENCHMARKS, PortfolioBenchmarkService
from services.portfolio_dashboard_service import PortfolioDashboardService
from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_dividend_calendar import (
    HoldingMonthDividend,
    PortfolioDividendCalendar,
    build_portfolio_dividend_calendar,
    create_month_comparison_chart,
    create_month_payers_chart,
)
from services.portfolio_dividend_growth_service import PortfolioDividendGrowthService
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
from services.sector_exposure import holding_allocation_label, holding_dividend_note
from ui.charts import show_chart
from ui.components import UIComponents
from ui.dividend_timing_display import dividend_timing_legend, render_dividend_timing_dataframe
from ui.portfolio_home import PORTFOLIO_VIEW_HOLDING, PORTFOLIO_VIEW_OVERVIEW
from ui.portfolio_manage_panel import render_tab_refresh_button
from ui.theme import (
    PORTFOLIO_TAB_SCOPES,
    current_portfolio_section_key,
    portfolio_data_ready,
    portfolio_section_ready,
    render_portfolio_status_line,
)
from ui.views import SingleStockView
from utils.formatting import format_currency, format_large_number

if TYPE_CHECKING:
    from data_ingestion.dividend_income_store import MonthlyNetDividend
    from data_ingestion.models import StockDocument
    from services.portfolio_context import PortfolioContext
    from services.portfolio_dividend_cash import PostedDividendPayer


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
    def _render_tab_header(
        tab_key: str, *, show_refresh: bool = False, title: str | None = None
    ) -> None:
        title = title or PORTFOLIO_TAB_SCOPES[tab_key][0]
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
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
        posted_gross: dict[str, float],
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
                    "Est. annual gross USD": row.annual_income,
                    "Posted gross USD": posted_gross.get(row.ticker),
                    "Est. yield on cost %": 100 * row.annual_income / row.acquisition_value
                    if row.annual_income is not None and row.acquisition_value > 0
                    else None,
                    "Est. annual dividend / share (USD)": row.dividend_per_share,
                    "Dividend yield %": row.dividend_yield_pct,
                    "Share of est. income %": row.income_weight_pct,
                    "Est. Avg Price": row.estimated_avg_price,
                    "Medium Price Last 365 Days": row.medium_price_365d,
                    "180 Day Price": row.price_180d,
                    "365 Day Price": row.price_365d,
                    "180": row.change_180d_pct,
                    "365 Day %": row.change_365d_pct,
                    "Weight %": row.weight_pct,
                    "Growth Years": row.growth_years,
                    "Commission": row.commission,
                    "Sector": holding_allocation_label(row),
                    "% of Total Acquisitions": row.acquisition_share_pct,
                    "Evaluare Analisti": row.analyst_rating,
                    "P/FCF": row.price_to_fcf,
                    "Dividend note": holding_dividend_note(row),
                    "Market ex-date": row.ex_dividend_date,
                    "Market pay date": row.dividend_pay_date,
                    "Data Source": row.data_source,
                    # Status badges: ⏳ = price being refreshed, 📉 = thin history
                    "Status": _row_status_badge(row),
                }
                for row in rows
            ]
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

    @staticmethod
    def _dividend_calendar_frame(payments: list[HoldingMonthDividend], today: date) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "Ticker": item.symbol,
                    "Pay Date": item.payment_date,
                    "Source": item.source_label,
                    "Gross USD": item.expected_cash,
                    "Net USD": item.net_cash,
                    "Timing": classify_dividend_timing(
                        today=today,
                        ex_date=item.ex_date,
                        pay_date=item.payment_date,
                        status=item.status,
                    ),
                    "Ex-Date": item.ex_date,
                    "Per Share": item.per_share,
                    "Shares": item.shares,
                    "Company": item.company,
                }
                for item in sorted(
                    payments, key=lambda item: (item.payment_date or date.max, item.symbol)
                )
            ]
        )

    @staticmethod
    def _render_upcoming_dividend_events(
        calendar: PortfolioDividendCalendar, rows: list[PortfolioDetailRow]
    ) -> None:
        today = calendar.reference_date
        active = [
            item
            for month in calendar.months[1:]
            for item in month.holdings
            if item.status != "received"
        ]
        next_payment = min(
            (
                item
                for item in active
                if item.payment_date is not None and item.payment_date >= today
            ),
            key=lambda item: (
                item.payment_date or date.max,
                item.status != "accrued",
                item.status != "scheduled",
                item.symbol,
            ),
            default=None,
        )
        ex_dates = [
            (row.ex_dividend_date, row.ticker)
            for row in rows
            if row.ex_dividend_date is not None and row.ex_dividend_date >= today
        ]
        ex_dates.extend(
            (item.ex_date, item.symbol)
            for item in active
            if item.ex_date is not None and item.ex_date >= today
        )
        next_ex = min(ex_dates, default=None)
        tickers = sorted({row.ticker for row in rows})
        if next_payment is None and next_ex is None:
            return
        payment_col, ex_col = st.columns(2)
        with payment_col:
            if next_payment is not None and next_payment.status in {"estimated", "projected"}:
                st.caption("Next estimated payment")
            else:
                st.caption("Next cash date")
            if next_payment and next_payment.payment_date is not None:
                if st.button(
                    f"{next_payment.payment_date:%d %b %Y} · {next_payment.symbol} · "
                    f"${next_payment.expected_cash:,.2f} gross",
                    key="dividend_next_payment",
                    width="stretch",
                ):
                    _set_holding_selection(next_payment.symbol, nav_tickers=tickers)
                st.caption(
                    {
                        "accrued": "Pending IBKR accrual",
                        "scheduled": "Market pay date · amount estimated",
                    }.get(next_payment.status, "Market estimate")
                )
            else:
                st.caption("No dated payments in the outlook")
        with ex_col:
            st.caption("Next recorded ex-dividend date")
            if next_ex:
                ex_date, ticker = next_ex
                if st.button(
                    f"{ex_date:%d %b %Y} · {ticker}",
                    key="dividend_next_ex_date",
                    width="stretch",
                ):
                    _set_holding_selection(ticker, nav_tickers=tickers)
            else:
                st.caption("No upcoming ex-dividend date on file")

    @classmethod
    @st.fragment
    def _render_dividend_schedule(
        cls, calendar: PortfolioDividendCalendar, rows: list[PortfolioDetailRow]
    ) -> None:
        st.markdown("#### Payment schedule")
        tickers = sorted({row.ticker for row in rows})
        month_col, holding_col, source_col = st.columns(3)
        months = {month.month_start: month for month in calendar.months}
        month_dates = list(months)
        ticker_options = ["All holdings", *tickers]
        source_options = ["All sources", "Posted cash", "IBKR accrual", "Market estimate"]
        month_key = "dividend_payment_month"
        ticker_key = "dividend_payment_holding"
        source_key = "dividend_payment_source"
        saved_filters = st.session_state.get("_dividend_schedule_filters", {})
        filter_options: dict[str, tuple[list[date] | list[str], date | str]] = {
            month_key: (month_dates, calendar.current_month.month_start),
            ticker_key: (ticker_options, ticker_options[0]),
            source_key: (source_options, source_options[0]),
        }
        for key, (options, default) in filter_options.items():
            selected = st.session_state.get(key, saved_filters.get(key, default))
            value = selected if selected in options else default
            if st.session_state.get(key) != value:
                st.session_state[key] = value

        month_date = (
            month_col.selectbox(
                "Payment month",
                month_dates,
                index=None,
                format_func=lambda month: f"{month:%B %Y}",
                key=month_key,
            )
            or calendar.current_month.month_start
        )
        ticker_filter = (
            holding_col.selectbox("Holding", ticker_options, index=None, key=ticker_key)
            or ticker_options[0]
        )
        source_filter = (
            source_col.selectbox("Source", source_options, index=None, key=source_key)
            or source_options[0]
        )
        st.session_state["_dividend_schedule_filters"] = {
            month_key: month_date,
            ticker_key: ticker_filter,
            source_key: source_filter,
        }
        month = months[month_date]
        payments = [
            item
            for item in month.holdings
            if (ticker_filter == "All holdings" or item.symbol == ticker_filter)
            and (source_filter == "All sources" or item.source_label == source_filter)
        ]
        if not payments:
            st.caption("No dividend entries match this selection.")
            return

        frame = cls._dividend_calendar_frame(payments, calendar.reference_date)
        dividend_timing_legend(selectable=True)
        selection = render_dividend_timing_dataframe(
            frame,
            table_key=f"portfolio_monthly_payer_table_{month.month_start}_{ticker_filter}_{source_filter}",
        )
        selected = getattr(getattr(selection, "selection", None), "rows", None)
        if selected:
            _set_holding_selection(frame.iloc[selected[0]]["Ticker"], nav_tickers=tickers)

        with st.expander("Chart of matching payments"):
            payers_chart = create_month_payers_chart(payments, month.label)
            if payers_chart:
                show_chart(payers_chart, width="stretch", key="portfolio_monthly_payers")

    @classmethod
    def _render_monthly_dividend_exposure(
        cls,
        rows: list[PortfolioDetailRow],
        preload: PortfolioAnalysisPreload,
    ) -> None:
        """Monthly dividend cash forecast and payer chart with drill-down."""
        from services.portfolio_context import create_portfolio_context
        from services.portfolio_dividend_cash import (
            collect_dividend_data_warnings,
            render_dividend_data_warnings_streamlit,
            resolve_dividend_documents,
        )

        ctx = create_portfolio_context()
        holdings = ctx.portfolio.list_open_holdings()
        if not holdings:
            return

        vector_docs, statuses = resolve_dividend_documents(holdings, preload)
        row_dates = {row.ticker: (row.ex_dividend_date, row.dividend_pay_date) for row in rows}
        calendar = build_portfolio_dividend_calendar(
            holdings,
            vector_docs=vector_docs,
            stock_data=preload.stock_data,
            row_dates=row_dates,
            receipt_store=ctx.receipts,
            months_ahead=12,
        )

        render_dividend_data_warnings_streamlit(
            collect_dividend_data_warnings(holdings, vector_docs, statuses, rows=rows)
        )
        current = calendar.current_month

        period = f"{current.month_start:%B %Y} · Open holdings · USD"
        if calendar.statement_through is not None:
            period += f" · Latest IBKR statement through {calendar.statement_through:%d %b %Y}"
        st.caption(period)
        market_sources = sorted(
            {
                source
                for status in statuses.values()
                for source in status.payment_date_sources
                if source in MARKET_DIVIDEND_SOURCES
            }
        )
        if market_sources:
            st.caption(f"Market dates supported by {', '.join(market_sources)}")

        month_totals: dict[date, dict[str, float | None]] = {}
        for month in calendar.months:
            payment_statuses = {item.status for item in month.holdings}
            month_totals[month.month_start] = {
                "Posted gross USD": month.received_cash if "received" in payment_statuses else None,
                "Posted net USD": month.posted_net_cash,
                "Pending IBKR gross USD": month.accrued_cash
                if "accrued" in payment_statuses
                else None,
                "Market estimate gross USD": month.market_estimate_cash
                if payment_statuses & {"estimated", "scheduled", "projected"}
                else None,
            }
        totals = month_totals[current.month_start]
        posted, pending, market = st.columns(3)
        gross, net = totals["Posted gross USD"], totals["Posted net USD"]
        posted.metric("Posted cash · gross", f"${gross:,.2f}" if gross is not None else "—")
        posted.caption(
            f"${net:,.2f} net after withholding" if net is not None else "No posted receipts"
        )

        accrued = totals["Pending IBKR gross USD"]
        pending.metric("Pending IBKR · gross", f"${accrued:,.2f}" if accrued is not None else "—")
        if accrued is not None:
            due = sum(
                item.expected_cash
                for item in current.holdings
                if item.status == "accrued"
                and item.payment_date is not None
                and item.payment_date <= calendar.reference_date
            )
            later = round(accrued - due, 2)
            note = f"${due:,.2f} due by {calendar.reference_date:%d %b}"
            if later:
                note += f" · ${later:,.2f} scheduled later this month"
            pending.caption(note)
        else:
            pending.caption("No pending broker accruals")

        estimate = totals["Market estimate gross USD"]
        market.metric(
            "Market estimates · gross", f"${estimate:,.2f}" if estimate is not None else "—"
        )
        market.caption(
            "Unconfirmed by broker" if estimate is not None else "No unmatched estimates"
        )

        cls._render_upcoming_dividend_events(calendar, rows)
        cls._render_dividend_schedule(calendar, rows)
        with st.expander("Monthly outlook · 12 months ahead"):
            future = calendar.months[2:]
            st.caption(
                f"{future[0].month_start:%b %Y} – {future[-1].month_start:%b %Y} · Gross USD"
            )
            ibkr, market = st.columns(2)
            for column, label, field in (
                (ibkr, "Pending IBKR accruals", "Pending IBKR gross USD"),
                (market, "Market dividend estimates", "Market estimate gross USD"),
            ):
                amounts = [
                    amount
                    for month in future
                    if (amount := month_totals[month.month_start][field]) is not None
                ]
                column.metric(label, f"${sum(amounts):,.2f}" if amounts else "—")
            st.caption(
                "Future amounts use open holdings and available payout history. Projected dates can change."
            )
            comparison = create_month_comparison_chart(calendar)
            if comparison:
                show_chart(comparison, width="stretch", key="portfolio_monthly_comparison")
            st.dataframe(
                pd.DataFrame(
                    [{"Month": f"{month:%b %Y}", **sums} for month, sums in month_totals.items()]
                ),
                width="stretch",
                hide_index=True,
                column_config={
                    column: st.column_config.NumberColumn(format="$%.2f") for column in totals
                },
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

        section = current_portfolio_section_key()
        back_section = section if section in {"dividends", "dividend_growth"} else "dashboard"
        back_label = (
            "Portfolio growth"
            if back_section == "dividend_growth"
            else PORTFOLIO_TAB_SCOPES[back_section][0]
        )
        nav_bar = st.columns([2, 5, 2])
        with nav_bar[0]:
            if st.button(f"← {back_label}", type="primary", width="stretch", key="holding_back"):
                from ui.portfolio_home import navigate_to_portfolio_section

                navigate_to_portfolio_section(back_section)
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
        focus_row = next((row for row in rows if row.ticker == selected_symbol), None)
        if focus_row is not None:
            from services.portfolio_context import create_portfolio_context

            with st.expander("Dividend cash for this holding", expanded=True):
                cls._render_holding_dividend_cash(focus_row, vector_doc, create_portfolio_context())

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
            sector_pie = allocation.create_sector_pie(sector_df)
            if sector_pie:
                show_chart(
                    sector_pie,
                    width="stretch",
                    key=f"{key_prefix}_sector_pie",
                )
        with chart_right:
            cap_pie = allocation.create_market_cap_pie(cap_df)
            if cap_pie:
                show_chart(
                    cap_pie,
                    width="stretch",
                    key=f"{key_prefix}_mcap_pie",
                )

        sector_bar = allocation.create_sector_bar(sector_df)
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
    def _render_dashboard_history(cls, rows: list[PortfolioDetailRow] | None) -> None:
        """Show monthly performance in Home's History tab."""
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

    @staticmethod
    def _render_linked_growth_table(
        frame: pd.DataFrame, *, table_key: str, column_config: dict[str, Any]
    ) -> None:
        from ui.portfolio_home import set_holding_selection

        tickers = frame["Ticker"].tolist()

        def open_selected_holding() -> None:
            rows_selected = st.session_state[table_key]["selection"]["rows"]
            if rows_selected and 0 <= rows_selected[0] < len(tickers):
                selected = tickers[rows_selected[0]]
                st.session_state.pop(table_key, None)
                set_holding_selection(selected, nav_tickers=tickers, rerun=False)

        st.dataframe(
            frame,
            width="stretch",
            hide_index=True,
            key=table_key,
            selection_mode="single-row",
            on_select=open_selected_holding,
            column_config={"Ticker": st.column_config.TextColumn(pinned=True), **column_config},
        )

    @classmethod
    def _render_business_growth(
        cls, rows: list[PortfolioDetailRow], preload: PortfolioAnalysisPreload
    ) -> None:
        from services.clear_dividend_risk import load_risk_documents
        from services.portfolio_open_holdings import filter_open_portfolio_rows
        from services.portfolio_session import is_demo_session
        from services.research_screen import owned_company_growth
        from ui.design_system import render_metric_grid

        active = (
            [row for row in rows if row.shares > 0]
            if is_demo_session()
            else filter_open_portfolio_rows(rows)
        )
        if not active:
            st.info("Add holdings to compare business growth across your portfolio.")
            return
        documents = load_risk_documents(
            [row.ticker for row in active], documents=preload.vector_docs
        )
        frame = pd.DataFrame(owned_company_growth(active, documents))
        growing = frame["Business trend"].eq("Both growing")
        declining = frame["Business trend"].eq("Both declining")
        comparable = frame["Business trend"].isin(
            ["Both growing", "Both declining", "Mixed or flat"]
        )
        priced = frame["Market value USD"].sum()
        declining_share = (
            f"{frame.loc[declining, 'Market value USD'].sum() / priced:.1%}"
            if priced > 0
            and (not declining.any() or frame.loc[declining, "Market value USD"].notna().all())
            else "—"
        )
        render_metric_grid(
            [
                (
                    "Growth data coverage",
                    f"{comparable.sum()} of {len(frame)} holdings",
                    "Sales and earnings growth available",
                    False,
                ),
                (
                    "Sales and earnings both up",
                    f"{growing.sum()} holdings",
                    "Year-over-year changes from the market library",
                    True,
                ),
                (
                    "Exposure to declining businesses",
                    declining_share,
                    f"{declining.sum()} holdings with sales and earnings down · share of priced value",
                    False,
                ),
            ]
        )
        st.caption(
            "Growth figures are year over year. Library update dates and available reporting "
            "periods are shown separately. Funds and REITs have their own labels."
        )

        search_col, filter_col, sort_col = st.columns([1.4, 1, 1], gap="small")
        query = search_col.text_input(
            "Find a holding", placeholder="Ticker or company", key="owned_growth_search"
        ).strip()
        view = filter_col.selectbox(
            "Show",
            ["All holdings", "Both growing", "Both declining", "Mixed or flat", "Data gaps"],
            key="owned_growth_filter",
        )
        sorts = {
            "Market value": ("Market value USD", False),
            "Revenue growth": ("Revenue YoY %", False),
            "Earnings growth": ("Earnings YoY %", False),
            "Lowest earnings growth": ("Earnings YoY %", True),
            "Free cash flow growth": ("FCF YoY %", False),
        }
        order = sort_col.selectbox("Sort by", sorts, key="owned_growth_sort")
        if query:
            frame = frame[
                frame["Ticker"].str.contains(query, case=False, regex=False)
                | frame["Company"].str.contains(query, case=False, regex=False)
            ]
        if view == "Data gaps":
            frame = frame[
                frame["Business trend"].isin(
                    ["Data incomplete", "Older report", "Invalid report date"]
                )
            ]
        elif view != "All holdings":
            frame = frame[frame["Business trend"].eq(view)]
        if frame.empty:
            st.info("No holdings match this search and filter.")
            return

        sort_column, ascending = sorts[order]
        frame = frame.sort_values([sort_column, "Ticker"], ascending=[ascending, True])
        st.caption(f"{len(frame)} of {len(active)} holdings · Select a row to open its analysis")
        cls._render_linked_growth_table(
            frame,
            table_key="owned_growth_positions",
            column_config={
                **{
                    column: st.column_config.NumberColumn(format="%+.1f%%")
                    for column in ("Revenue YoY %", "Earnings YoY %", "FCF YoY %", "1Y price %")
                },
                "Business trend": st.column_config.TextColumn(width="medium"),
                "Market value USD": st.column_config.NumberColumn("Market value", format="dollar"),
                "Forward P/E": st.column_config.NumberColumn(
                    format="%.1fx", help="Price divided by estimated future earnings."
                ),
                "Report period": st.column_config.DateColumn(format="DD MMM YYYY"),
                "Library updated": st.column_config.DateColumn(format="DD MMM YYYY"),
            },
        )

        if st.toggle("Show revenue and earnings comparison", key="owned_growth_chart"):
            import plotly.express as px

            from utils.chart_theme import style_figure

            chart_rows = frame[comparable.reindex(frame.index)]
            if chart_rows.empty:
                st.caption("No matching holdings have comparable sales and earnings figures.")
                return
            figure = px.scatter(
                chart_rows,
                x="Revenue YoY %",
                y="Earnings YoY %",
                color="Business trend",
                color_discrete_map={
                    "Both growing": "#34d399",
                    "Both declining": "#f87171",
                    "Mixed or flat": "#fbbf24",
                },
                hover_name="Ticker",
                hover_data=["Company", "Market value USD"],
                height=360,
            )
            figure.add_hline(y=0, line_dash="dot", line_color="#64748b")
            figure.add_vline(x=0, line_dash="dot", line_color="#64748b")
            show_chart(style_figure(figure), width="stretch", key="owned_growth_scatter")

    @classmethod
    def _render_dividend_growth_page(cls) -> None:
        """Compare regular annual dividends per share across holdings."""
        from auth.user_context import current_user_id, resolve_portfolio_db_path
        from ui.design_system import render_metric_grid
        from utils.portfolio_db import compute_portfolio_db_fingerprint

        try:
            db_path = resolve_portfolio_db_path()
            fingerprint = compute_portfolio_db_fingerprint(db_path)
            growth_data = _load_dividend_growth((db_path, current_user_id(), fingerprint))
        except Exception as exc:
            st.warning(f"Could not load dividend history: {exc}")
            return

        if not growth_data:
            st.info("No regular dividend history is available for the open holdings.")
            return

        year = date.today().year - 1
        annual_changes = {item.symbol: item.annual_growth_pct.get(year) for item in growth_data}
        raised = {
            symbol for symbol, value in annual_changes.items() if value is not None and value > 0
        }
        lower = {
            symbol for symbol, value in annual_changes.items() if value is not None and value < 0
        }
        comparable = sum(value is not None for value in annual_changes.values())
        render_metric_grid(
            [
                (
                    "Comparable payout history",
                    f"{comparable} of {len(growth_data)} payers",
                    f"{year - 1} to {year}",
                    False,
                ),
                (
                    "Higher regular payouts",
                    f"{len(raised)} holdings",
                    f"{year} vs {year - 1} per share",
                    True,
                ),
                (
                    "Lower regular payouts",
                    f"{len(lower)} holdings",
                    f"{year} vs {year - 1} per share",
                    False,
                ),
            ]
        )
        st.caption(
            "Regular payouts are grouped by ex-date. Growth compares completed years with similar "
            "payment schedules. YTD shows regular dividends observed so far."
        )

        search_col, filter_col = st.columns(2, gap="small")
        query = (
            search_col.text_input(
                "Find a payer", placeholder="Ticker or company", key="payout_growth_search"
            )
            .strip()
            .casefold()
        )
        view = filter_col.selectbox(
            "Show",
            ["All payers", "Higher payouts", "Lower payouts", "Missing comparison"],
            key="payout_growth_filter",
        )
        permitted = {
            "All payers": set(annual_changes),
            "Higher payouts": raised,
            "Lower payouts": lower,
            "Missing comparison": {
                symbol for symbol, value in annual_changes.items() if value is None
            },
        }[view]
        filtered = [
            item
            for item in growth_data
            if item.symbol in permitted
            and (query in item.symbol.casefold() or query in item.company.casefold())
        ]
        if not filtered:
            st.info("No payers match this search and filter.")
            return

        service = PortfolioDividendGrowthService()
        matrix = service.annual_matrix_dataframe(filtered)
        yoy_column = f"{year} growth %"
        matrix.insert(2, yoy_column, [annual_changes[item.symbol] for item in filtered])
        matrix = matrix.sort_values(yoy_column, ascending=False, ignore_index=True)
        st.caption(
            f"{len(filtered)} of {len(growth_data)} payers · Select a row to open its analysis"
        )
        cls._render_linked_growth_table(
            matrix,
            table_key="payout_growth_positions",
            column_config={
                **{
                    column: st.column_config.NumberColumn(format="$%.4f")
                    for column in matrix.columns
                    if column.split(" ", 1)[0].isdigit() and column != yoy_column
                },
                yoy_column: st.column_config.NumberColumn(format="%+.2f%%"),
                "CAGR %": st.column_config.NumberColumn(format="%+.2f%%"),
                "Growth years": st.column_config.NumberColumn("Consecutive increases", format="%d"),
            },
        )
        st.download_button(
            "Download payout growth CSV",
            matrix.to_csv(index=False),
            "portfolio_dividend_growth.csv",
            "text/csv",
            key="dividend_growth_csv",
        )

        chart_view = st.segmented_control(
            "Payout chart",
            ["Per-share history", "Year-over-year heatmap", "Income illustration"],
            key="portfolio_payout_chart",
        )
        if chart_view == "Per-share history":
            tickers = [item.symbol for item in filtered]
            selected = st.multiselect(
                "Holdings to compare",
                tickers,
                default=tickers[:5],
                key="dividend_growth_ticker_filter",
            )
            items = [item for item in filtered if item.symbol in selected]
            chart = service.create_growth_lines_chart(items, max_lines=len(items))
        elif chart_view == "Year-over-year heatmap":
            chart = service.create_yoy_heatmap(filtered)
        elif chart_view == "Income illustration":
            st.caption(
                "Illustration using today's shares and historical regular dividends per share."
            )
            chart = service.create_portfolio_cash_chart(filtered)
        else:
            return

        if chart is not None:
            show_chart(chart, width="stretch", key="dividend_growth_selected_chart")
        else:
            st.caption("No chart data for this selection.")

    @classmethod
    def _render_dividends_tab(
        cls,
        rows: list[PortfolioDetailRow] | None = None,
        preload: PortfolioAnalysisPreload | None = None,
    ) -> None:
        """Monthly dividend calendar plus net cash received (after tax)."""
        from services.portfolio_dividend_cash import ensure_dividend_cash_materialized
        from services.portfolio_open_holdings import filter_open_portfolio_rows
        from services.portfolio_session import is_demo_session
        from ui.beta_disclaimer import render_research_disclaimer
        from ui.beta_feedback import render_beta_feedback
        from ui.user_guidance import (
            mark_dividend_dashboard_viewed,
            render_dividend_terms_help,
        )

        mark_dividend_dashboard_viewed()

        if ensure_dividend_cash_materialized():
            st.info("Updating dividend estimates from your holdings in the background.", icon="⏳")

        active = rows or []
        if active and not is_demo_session():
            active = filter_open_portfolio_rows(active)
        view = "Posted cash"
        if active and preload is not None:
            modes = ["Calendar & forecast", "Posted cash"]
            view = (
                st.segmented_control(
                    "Dividend income view",
                    modes,
                    default=st.session_state.get("_dividend_income_mode", modes[0]),
                    label_visibility="collapsed",
                    key="dividend_income_mode",
                )
                or modes[0]
            )
            st.session_state["_dividend_income_mode"] = view

        if view == "Calendar & forecast" and active and preload is not None:
            st.markdown("##### Monthly dividend calendar")
            cls._render_monthly_dividend_exposure(active, preload)
            st.divider()
            from ui.portfolio_summary import render_dividend_focus_block

            render_dividend_focus_block(active)
        else:
            st.markdown("##### Posted dividend history")
            cls._render_dividend_income_page(preload=preload)
        st.divider()
        render_dividend_terms_help(expanded=False)
        render_research_disclaimer(compact=True)
        render_beta_feedback(page="Dividend income", key_suffix="dividend_income")

    @classmethod
    def _render_dividend_income_page(
        cls,
        *,
        preload: PortfolioAnalysisPreload | None = None,
    ) -> None:
        """Net dividend cash received (after withholding tax)."""
        from services.portfolio_context import create_portfolio_context

        ctx = create_portfolio_context()
        service = PortfolioDividendIncomeService(store=ctx.dividends)
        history = service.income_history(
            holdings=ctx.portfolio.list_open_holdings(), preload=preload
        )
        records = history.received
        if records:
            cls._render_posted_dividend_history(service, records, history.posted_payers_ytd)
        else:
            from ui.user_guidance import render_actionable_empty_state

            render_actionable_empty_state(
                title="No posted dividend receipts",
                description="Import broker cash transactions to see gross and net dividends received.",
                icon="💸",
                primary_action_label="Import dividend transactions",
                primary_action_route="manage:import",
                secondary_action_label="How dividends are calculated",
                secondary_action_route="help:dividends",
                key_prefix="empty_div_history",
            )
        for label, entries, qualifier in (
            ("Historical market estimates", history.estimated, "Est. "),
            (
                f"Pending IBKR accruals due through {date.today():%d %b %Y}",
                history.accrued,
                "Est. ",
            ),
            ("Saved monthly totals · source unavailable", history.stored, ""),
        ):
            if entries:
                with st.expander(label):
                    st.dataframe(
                        service.detail_dataframe(entries),
                        width="stretch",
                        hide_index=True,
                        column_config={
                            "Gross $": st.column_config.NumberColumn("Gross USD", format="$%.2f"),
                            "Net $": st.column_config.NumberColumn(
                                f"{qualifier}Net USD", format="$%.2f"
                            ),
                            "Tax withheld $": st.column_config.NumberColumn(
                                f"{qualifier}Withholding USD", format="$%.2f"
                            ),
                            "Tax %": st.column_config.NumberColumn(
                                f"{qualifier}Withholding %", format="%.2f%%"
                            ),
                        },
                    )

    @staticmethod
    def _render_posted_dividend_history(
        service: PortfolioDividendIncomeService,
        records: list[MonthlyNetDividend],
        payers: tuple[PostedDividendPayer, ...],
    ) -> None:
        summary = service.summarize(records, ytd_year=date.today().year)

        pivot = service.pivot_net_dataframe(records)
        yearly = service.yearly_summary(records)
        detail = service.detail_dataframe(records)

        first = min(date(item.year, item.month, 1) for item in records)
        last = max(date(item.year, item.month, 1) for item in records)
        period = f"{first:%b %Y} – {last:%b %Y}" if first != last else f"{first:%b %Y}"
        st.caption(f"{period} · All imported holdings, including sold positions · USD")

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.metric("Posted gross", f"${summary.total_gross_usd:,.2f}")
        with c2:
            st.metric("Tax withheld", f"${summary.total_tax_usd:,.2f}")
        with c3:
            st.metric("Posted net", f"${summary.total_net_usd:,.2f}")
        with c4:
            ytd_posted = any(item.year == summary.ytd_year for item in records)
            st.metric(
                f"{summary.ytd_year} net to date",
                f"${summary.ytd_net_usd:,.2f}" if ytd_posted else "—",
            )

        if payers:
            st.markdown(f"#### {summary.ytd_year} posted cash by holding")
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Ticker": payer.symbol,
                            "Posted gross": payer.gross_usd,
                            "Posted net": payer.net_usd,
                            "Entries": payer.entries,
                            "Latest payment": payer.last_payment,
                        }
                        for payer in payers
                    ]
                ),
                width="stretch",
                hide_index=True,
                column_config={
                    "Ticker": st.column_config.TextColumn(pinned=True),
                    "Posted gross": st.column_config.NumberColumn(format="dollar"),
                    "Posted net": st.column_config.NumberColumn(format="dollar"),
                    "Latest payment": st.column_config.DateColumn(format="DD MMM YYYY"),
                },
            )

        st.markdown("#### Posted gross by quarter · USD")
        from services.portfolio_dividend_quarters import (
            pivot_quarterly_gross_dataframe,
            quarterly_gross_from_monthly_records,
        )

        quarter_pivot = pivot_quarterly_gross_dataframe(
            quarterly_gross_from_monthly_records(records)
        )
        if not quarter_pivot.empty:
            q_year_cols = [column for column in quarter_pivot.columns if column != "Quarter"]
            st.dataframe(
                quarter_pivot,
                width="stretch",
                hide_index=True,
                column_config={
                    col: st.column_config.NumberColumn(format="$%.2f") for col in q_year_cols
                },
            )

        st.markdown("#### Posted net by month · USD")
        year_cols = [column for column in pivot.columns if column != "Month"]
        st.dataframe(
            pivot,
            width="stretch",
            hide_index=True,
            column_config={col: st.column_config.NumberColumn(format="$%.2f") for col in year_cols},
        )

        st.markdown("#### Posted dividends by year · USD")
        st.caption(
            f"Highest posted net · {summary.best_year} · ${summary.best_year_net:,.2f}"
            f" · Average net per month with receipts · ${summary.avg_monthly_net:,.2f}"
        )
        posted_columns = {
            "Gross $": st.column_config.NumberColumn("Gross USD", format="$%.2f"),
            "Tax withheld $": st.column_config.NumberColumn("Tax withheld USD", format="$%.2f"),
            "Net $": st.column_config.NumberColumn("Net USD", format="$%.2f"),
            "Tax %": st.column_config.NumberColumn("Withholding %", format="%.2f%%"),
        }
        st.dataframe(
            yearly,
            width="stretch",
            hide_index=True,
            column_config=posted_columns,
        )

        with st.expander("Posted cash and withholding by month"):
            st.dataframe(
                detail,
                width="stretch",
                hide_index=True,
                column_config=posted_columns,
            )

        st.download_button(
            "Download posted dividends CSV",
            detail.to_csv(index=False),
            "dividend_income_monthly.csv",
            "text/csv",
            key="dividend_income_csv",
        )

        with st.expander("Charts of posted net dividends"):
            chart_left, chart_right = st.columns(2)
            with chart_left:
                yearly_chart = service.create_yearly_bar_chart(records)
                if yearly_chart:
                    show_chart(yearly_chart, width="stretch", key="dividend_income_yearly")
            with chart_right:
                cumulative = service.create_cumulative_chart(records)
                if cumulative:
                    show_chart(cumulative, width="stretch", key="dividend_income_cumulative")

            monthly_chart = service.create_monthly_by_year_chart(records)
            if monthly_chart:
                show_chart(monthly_chart, width="stretch", key="dividend_income_monthly_years")
            heatmap = service.create_heatmap_chart(records)
            if heatmap:
                show_chart(
                    heatmap,
                    width="stretch",
                    key="motion_dividend_heatmap",
                    title="Posted net dividend heatmap",
                    subtitle="Darker tiles show higher net cash for that month and year.",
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

    @staticmethod
    def _render_holding_dividend_cash(
        row: PortfolioDetailRow, document: StockDocument | None, ctx: PortfolioContext
    ) -> None:
        holding = ctx.portfolio.get_holding(row.ticker)
        dividends = ctx.detail.dividends_dataframe(
            row.ticker,
            document,
            current_shares=row.shares,
            tracking_since=holding.dividend_tracking_since if holding is not None else None,
        )
        if dividends.empty:
            st.caption("No posted receipts or historical estimates for this holding.")
            return

        first, last = dividends["Pay date"].min(), dividends["Pay date"].max()
        period = f"{first:%d %b %Y} – {last:%d %b %Y}" if first != last else f"{first:%d %b %Y}"
        gross = dividends["Gross USD"].sum()
        posted = dividends["Source"].eq("posted receipt").all()
        st.caption(f"{period} · Payment dates · USD")
        if posted:
            gross_col, net_col = st.columns(2)
            gross_col.metric("Posted gross", f"${gross:,.2f}")
            net_col.metric("Posted net", f"${dividends['Net USD'].sum():,.2f}")
        else:
            st.metric("Historical market estimate · gross", f"${gross:,.2f}")
            st.caption(
                "Market dividend per share × estimated shares on each ex-date. "
                "Without a purchase history, the estimate uses current shares."
            )

        st.dataframe(
            dividends if posted else dividends.drop(columns="Net USD"),
            width="stretch",
            hide_index=True,
            column_config={
                "Gross / share (USD)": st.column_config.NumberColumn(format="$%.4f"),
                "Shares": st.column_config.NumberColumn(format="%.4f"),
                "Gross USD": st.column_config.NumberColumn(format="$%.2f"),
                "Net USD": st.column_config.NumberColumn(format="$%.2f"),
                "Ex-date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                "Pay date": st.column_config.DateColumn(format="YYYY-MM-DD"),
            },
        )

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
        sym = symbol.upper()
        resolved, _ = load_resolved_portfolio_documents(
            [sym],
            documents=preload.vector_docs or None,
            stock_data=preload.stock_data,
        )
        document = resolved.get(sym)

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

        st.markdown("**Dividend cash for this holding**")
        cls._render_holding_dividend_cash(row, document, ctx)

        purchases_df = ctx.detail.purchases_dataframe(symbol)
        with st.expander(f"Buy / sell history · {len(purchases_df)} journal trades"):
            if purchases_df.empty:
                st.info("No journal entries for this ticker.")
            else:
                st.metric(
                    "Est. net cost of journal trades",
                    f"${purchases_df['Cost $'].sum():,.2f}",
                    help="USD. Sales reduce the total.",
                )
                st.dataframe(
                    purchases_df,
                    width="stretch",
                    hide_index=True,
                    column_config={
                        "Price $": st.column_config.NumberColumn(format="$%.2f"),
                        "Shares": st.column_config.NumberColumn(format="%+.4f"),
                        "Cost $": st.column_config.NumberColumn(format="$%.2f"),
                        "Cumulative shares": st.column_config.NumberColumn(format="%.4f"),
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

        from services.portfolio_context import create_portfolio_context
        from services.portfolio_holdings_summary import sort_positions_worst_first

        posted_gross = create_portfolio_context().detail.posted_gross_by_symbol(
            {row.ticker for row in rows}
        )
        df = cls._rows_to_dataframe(rows, preload, posted_gross)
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
            "Select a row for holding details. Annual estimates use current shares. "
            "Posted gross is cash before withholding across all imported dates for each ticker."
        )
        from services.portfolio_position_table import style_holdings_detail_dataframe

        display_df = style_holdings_detail_dataframe(filtered)
        table_selection = st.dataframe(
            display_df,
            width="stretch",
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key="portfolio_holdings_table",
            column_config={
                "Company": st.column_config.TextColumn(
                    help="Select a row to update the holding detail panel below."
                ),
                "Ticker": st.column_config.TextColumn(
                    help="Select a row to update the holding detail panel below.", pinned=True
                ),
                "P/E Ratio": st.column_config.NumberColumn(format="%.2f"),
                "Shares": st.column_config.NumberColumn(format="%.4f"),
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
                "Dividend yield %": st.column_config.NumberColumn(format="%.2f%%"),
                "Est. annual dividend / share (USD)": st.column_config.NumberColumn(format="$%.4f"),
                "Est. annual gross USD": st.column_config.NumberColumn(format="$%.2f"),
                "Share of est. income %": st.column_config.NumberColumn(format="%.2f%%"),
                "Posted gross USD": st.column_config.NumberColumn(format="$%.2f"),
                "Est. yield on cost %": st.column_config.NumberColumn(
                    format="%.2f%%",
                    help="Annual gross estimate divided by the holding's acquisition cost.",
                ),
                "Growth Years": st.column_config.NumberColumn(format="%d"),
                "Commission": st.column_config.NumberColumn(format="$%.2f"),
                "% of Total Acquisitions": st.column_config.NumberColumn(format="%.2f%%"),
                "P/FCF": st.column_config.NumberColumn(format="%.2f"),
                "Market ex-date": st.column_config.DateColumn(format="YYYY-MM-DD"),
                "Market pay date": st.column_config.DateColumn(format="YYYY-MM-DD"),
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
                help="Posted dividends, historical estimates, and journal trades for this position.",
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

        if section == "holdings":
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
            cls._render_tab_header("dividend_growth", show_refresh=True, title="Portfolio growth")
            choices = ("Payout growth", "Business growth")
            view = (
                st.segmented_control(
                    "Portfolio growth view",
                    choices,
                    default=st.session_state.get("_portfolio_growth_mode", choices[0]),
                    label_visibility="collapsed",
                    key="portfolio_growth_mode",
                )
                or choices[0]
            )
            st.session_state["_portfolio_growth_mode"] = view
            if view == "Business growth" and portfolio_preload:
                cls._render_business_growth(rows_loaded, portfolio_preload)
            else:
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
            set_portfolio_section,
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
            _ensure_yield_preload_if_needed()
            render_portfolio_home_header(
                rows_loaded, render_history=lambda: cls._render_dashboard_history(rows_loaded)
            )
            return

        section_ready = portfolio_section_ready(section_key) or (
            portfolio_data_ready() and rows_loaded
        )
        analysis_first = section_key in {"dividends", "dividend_growth"} and section_ready
        if analysis_first:
            st.button(
                "← Home",
                key="analysis_back_home",
                on_click=set_portfolio_section,
                args=("dashboard",),
            )
        else:
            render_portfolio_workspace_nav()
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
        if analysis_first:
            render_portfolio_workspace_nav()
