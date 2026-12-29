"""Compact portfolio sector exposure, optional targets and screener review cards."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from auth.user_context import current_user_id
from auth.user_store import UserStore
from data_ingestion.sp500_universe import SECTOR_TAXONOMY
from services.portfolio_details_service import PortfolioDetailRow
from services.sector_exposure import FUND_ALLOCATION_LABEL, build_sector_exposure
from ui.session_keys import RESEARCH_SCREEN_RESULT_KEY
from utils.chart_theme import style_figure


def _target_settings() -> dict[str, float]:
    user_id = current_user_id()
    if not user_id:
        return {}
    try:
        store = UserStore()
        targets = store.get_sector_targets(user_id)
    except Exception:
        st.warning("Sector target settings are unavailable. Showing actual allocation only.")
        return {}
    with st.expander("Optional sector targets", expanded=False):
        st.caption("Targets must total 100%. Balanced means within 1 percentage point of target.")
        with st.form(key=f"sector_targets_{user_id}"):
            edited = {}
            columns = st.columns(2)
            for index, sector in enumerate(SECTOR_TAXONOMY):
                with columns[index % 2]:
                    edited[sector] = st.number_input(
                        f"{sector} (%)",
                        min_value=0.0,
                        max_value=100.0,
                        value=float(targets.get(sector, 0.0)),
                        step=1.0,
                        key=f"sector_target_{user_id}_{index}",
                    )
            save = st.form_submit_button("Save targets")
            clear = st.form_submit_button("Remove targets")
        if save or clear:
            try:
                store.set_sector_targets(user_id, {} if clear else edited)
                targets = {} if clear else edited
                st.success("Sector targets removed." if clear else "Sector targets saved.")
            except ValueError as exc:
                st.warning(str(exc))
            except Exception:
                st.error("Could not save sector targets. Your previous settings were kept.")
    return targets


def render_sector_exposure(
    rows: Sequence[PortfolioDetailRow],
    *,
    screener_rows: Sequence[Mapping[str, Any]] | None = None,
    vector_docs: Mapping[str, Any] | None = None,
    stock_by_symbol: Mapping[str, Any] | None = None,
    compact: bool = False,
) -> None:
    st.subheader("Sector Exposure")
    if screener_rows is None:
        screener_rows = st.session_state.get(RESEARCH_SCREEN_RESULT_KEY)
    targets = _target_settings()
    industries = {}
    for row in rows:
        document = (vector_docs or {}).get(row.ticker)
        stock = (stock_by_symbol or {}).get(row.ticker)
        industries[row.ticker] = (
            getattr(stock, "industry", None) or getattr(document, "industry", None) or ""
        )
    result = build_sector_exposure(
        rows,
        target_weights=targets,
        screener_rows=screener_rows,
        industries=industries,
    )
    funds = [item for item in result["positions"] if item["sector"] == FUND_ALLOCATION_LABEL]
    direct_stocks = [
        item for item in result["positions"] if item["sector"] != FUND_ALLOCATION_LABEL
    ]
    no_dividends = [item["ticker"] for item in direct_stocks if item["dividend_note"]]
    overview = st.columns(3 if compact else 2)
    overview[0].metric(
        "Direct stock sectors" if funds else "Sectors covered",
        f"{result['sectors_covered']} / {result['sector_count']}",
    )
    largest = result["largest_sector"]
    overview[1].metric(
        "Largest sector",
        f"{largest['current_pct']:.1f}%" if largest else "Unavailable",
    )
    if compact:
        positions = [item for item in result["positions"] if item["exposure_pct"] is not None]
        largest_position = max(positions, key=lambda item: item["exposure_pct"], default=None)
        overview[2].metric(
            "Largest holding",
            f"{largest_position['ticker']} · {largest_position['exposure_pct']:.1f}%"
            if largest_position
            else "Unavailable",
        )
    if largest:
        st.caption(f"Largest sector: {largest['sector']} — {largest['current_pct']:.1f}%")
    if funds:
        st.caption(
            "Sector coverage and targets use direct stocks. Funds have a separate allocation."
        )
    if direct_stocks or not funds:
        st.write("**Missing:** " + (", ".join(result["missing_sectors"]) or "None"))
    if result["lowest_exposure_sectors"]:
        st.caption("Lowest exposure: " + ", ".join(result["lowest_exposure_sectors"]))
    if compact and result["allocation_total_pct"] is not None:
        st.write(
            "**Sector allocation:** "
            + " · ".join(
                f"{sector['sector']} {sector['current_pct']:.1f}%"
                for sector in result["sectors"]
                if sector["current_pct"] > 0
            )
        )
        if result["has_targets"] and any(
            sector["direct_stock_pct"] is not None for sector in result["sectors"]
        ):
            gaps = [
                sector["sector"]
                for sector in result["sectors"]
                if sector["status"] in {"Missing", "Underweight"} and sector["target_pct"] > 0
            ]
            st.caption("Below target: " + (", ".join(gaps) or "None"))
    for warning in result["warnings"]:
        st.warning(warning["message"])
    if not result["valuation_complete"]:
        st.caption(
            f"Known market value: ${result['known_market_value']:,.2f}. Complete prices before comparing exposure."
        )
    with (
        st.expander("Sector allocation and review candidates", expanded=False)
        if compact
        else nullcontext()
    ):
        if result["allocation_total_pct"] is not None:
            chart_rows = sorted(result["sectors"], key=lambda item: item["current_pct"])
            figure = go.Figure(
                go.Bar(
                    x=[item["current_pct"] for item in chart_rows],
                    y=[item["sector"] for item in chart_rows],
                    orientation="h",
                    text=[f"{item['current_pct']:.1f}%" for item in chart_rows],
                    textposition="auto",
                    marker_color="#2dd4bf",
                    hovertemplate="%{y}: %{x:.1f}%<extra></extra>",
                )
            )
            figure.update_layout(
                height=400,
                xaxis_title="Portfolio market value (%)",
                margin={"l": 0, "r": 10, "t": 10, "b": 25},
            )
            st.plotly_chart(
                style_figure(figure), use_container_width=True, key="sector_exposure_chart"
            )
        display = []
        for sector in result["sectors"]:
            item = {"Sector": sector["sector"], "Current": sector["current_pct"]}
            if result["has_targets"]:
                if funds:
                    item["Direct stock weight"] = sector["direct_stock_pct"]
                item.update({"Target": sector["target_pct"], "Gap": sector["gap_pp"]})
            item["Status"] = sector["status"] or (
                "Unclassified" if sector["sector"] == "Unknown" else "—"
            )
            display.append(item)
        st.dataframe(
            pd.DataFrame(display),
            hide_index=True,
            use_container_width=True,
            column_config={
                "Current": st.column_config.NumberColumn(format="%.1f%%"),
                "Direct stock weight": st.column_config.NumberColumn(format="%.1f%%"),
                "Target": st.column_config.NumberColumn(format="%.1f%%"),
                "Gap": st.column_config.NumberColumn(format="%+.1f pp"),
            },
        )
        if funds:
            st.markdown("#### ETFs and funds")
            for fund in funds:
                weight = fund["exposure_pct"]
                allocation = f" · {weight:.1f}% of portfolio" if weight is not None else ""
                dividend_label = fund["dividend_note"] or "Dividend data available"
                st.write(f"**{fund['ticker']}** · {dividend_label}{allocation}")
        if no_dividends:
            st.markdown("#### Stocks with no dividends recorded")
            st.write(", ".join(no_dividends))
        if not result["has_targets"]:
            st.caption(
                "No target allocation configured. Missing and lowest exposure describe coverage; they do not imply an underweight allocation."
            )
        if result["opportunities"]:
            st.markdown("#### Opportunities to review")
            if screener_rows is None:
                st.info(
                    "Existing screener results are unavailable. Sector gaps will show Wait until candidates can be checked."
                )
            for opportunity in result["opportunities"]:
                with st.expander(
                    f"{opportunity['sector']} · {opportunity['action']}",
                    expanded=bool(opportunity["candidates"]),
                ):
                    st.write(opportunity["reason"])
                    for candidate in opportunity["candidates"]:
                        with st.container(border=True):
                            st.markdown(f"**{candidate['ticker']} · {candidate['decision']}**")
                            metrics = st.columns(3)
                            metrics[0].metric("Total score", f"{candidate['total_score']:g}")
                            for column, field, label in (
                                (metrics[1], "dividend_yield_pct", "Dividend yield"),
                                (metrics[2], "dividend_cagr_5y", "5Y dividend CAGR"),
                            ):
                                value = candidate[field]
                                column.metric(
                                    label, f"{value:.1f}%" if value is not None else "Unavailable"
                                )
                            st.write(
                                f"{candidate['valuation']} · Source confidence: {candidate['source_confidence']}"
                            )
                            st.caption(f"{candidate['action']} · Risk: {candidate['key_risk']}")
                            if st.button(
                                "Open stock analysis",
                                key=f"sector_candidate_{opportunity['sector']}_{candidate['ticker']}",
                            ):
                                from ui.portfolio_home import set_sp500_research_selection

                                set_sp500_research_selection(candidate["ticker"])
