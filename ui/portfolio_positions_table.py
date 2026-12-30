"""Search, filter, and open portfolio holdings from Home."""

from __future__ import annotations

from typing import TYPE_CHECKING

import streamlit as st

if TYPE_CHECKING:
    from services.portfolio_details_service import PortfolioDetailRow

from services.portfolio_position_table import (
    build_home_positions_dataframe,
    style_home_positions_dataframe,
)
from ui.design_system import render_section_header
from ui.session_keys import HOME_POSITIONS_TABLE_KEY

_SORT_ORDERS = {
    "Largest market value": ("Value $", False),
    "Lowest unrealized P/L %": ("P/L %", True),
    "Highest estimated dividends": ("Est. dividends $", False),
}


def render_positions_table(
    rows: list[PortfolioDetailRow],
    *,
    priority_by_symbol: dict[str, str] | None = None,
    table_key: str = HOME_POSITIONS_TABLE_KEY,
) -> None:
    if not rows:
        return

    from ui.portfolio_home import set_holding_selection

    render_section_header("All positions")
    search_col, filter_col, sort_col = st.columns([2, 1.5, 1.5], gap="small")
    query = search_col.text_input(
        "Find a holding", placeholder="Ticker or company", key=f"{table_key}_search"
    ).strip()
    holding_filter = filter_col.selectbox(
        "Show",
        ("All holdings", "Priority alerts", "Estimated dividends", "Data gaps"),
        key=f"{table_key}_filter",
    )
    sort_order = sort_col.selectbox("Sort by", _SORT_ORDERS, key=f"{table_key}_sort")

    frame = build_home_positions_dataframe(rows, priority_by_symbol=priority_by_symbol)
    if query:
        frame = frame[
            frame["Ticker"].str.contains(query, case=False, regex=False)
            | frame["Company"].str.contains(query, case=False, regex=False)
        ]
    if holding_filter == "Priority alerts":
        frame = frame[frame["Priority alert"].ne("")]
    elif holding_filter == "Estimated dividends":
        frame = frame[frame["Est. dividends $"].gt(0)]
    elif holding_filter == "Data gaps":
        frame = frame[frame["Data gaps"].ne("")]

    if frame.empty:
        st.info("No holdings match. Change the search or filter to see more positions.")
        return

    sort_column, ascending = _SORT_ORDERS[sort_order]
    frame = frame.sort_values(
        [sort_column, "Ticker"], ascending=[ascending, True], ignore_index=True
    )
    focus_column = {"Priority alerts": "Priority alert", "Data gaps": "Data gaps"}.get(
        holding_filter
    )
    if focus_column is not None:
        frame.insert(1, focus_column, frame.pop(focus_column))
    nav_tickers = frame["Ticker"].tolist()

    def open_selected_holding() -> None:
        selected = st.session_state[table_key]["selection"]["rows"]
        if selected and 0 <= selected[0] < len(nav_tickers):
            set_holding_selection(nav_tickers[selected[0]], nav_tickers=nav_tickers, rerun=False)

    st.caption(f"{len(frame)} of {len(rows)} holdings · Select a row to open its analysis")

    st.dataframe(
        style_home_positions_dataframe(frame),
        width="stretch",
        hide_index=True,
        on_select=open_selected_holding,
        selection_mode="single-row",
        key=table_key,
        column_config={
            "Ticker": st.column_config.TextColumn(
                width="small",
                pinned=True,
                help="Click the row to open full analysis for this holding.",
            ),
            "Company": st.column_config.TextColumn(width="medium"),
            "Data gaps": st.column_config.TextColumn(
                width="large",
                help="Missing or stale prices, missing income estimates, and thin dividend history.",
            ),
            "Priority alert": st.column_config.TextColumn(
                help="Critical or High alerts from Needs attention.",
            ),
            "P/L %": st.column_config.NumberColumn(
                format="%+.1f%%",
                help="Unrealized gain/loss on cost basis.",
            ),
            "Est. dividends $": st.column_config.NumberColumn(
                "Annual div. est.",
                format="dollar",
                help="Estimated annual gross USD from current shares and available dividend rates.",
            ),
            "Day %": st.column_config.NumberColumn(
                format="%+.2f%%",
                help="Today's price change vs previous close.",
            ),
            "1Y %": st.column_config.NumberColumn(
                format="%+.1f%%",
                help="Price change vs ~12 months ago.",
            ),
            "Yield %": st.column_config.NumberColumn(format="%.2f%%"),
            "Weight %": st.column_config.NumberColumn(format="%.1f%%"),
            "Value $": st.column_config.NumberColumn("Market value", format="dollar"),
            "Sector": st.column_config.TextColumn(width="medium"),
        },
    )
