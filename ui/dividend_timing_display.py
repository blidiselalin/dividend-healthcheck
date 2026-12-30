"""Styled tables for dividend payment timing and source."""

from __future__ import annotations

from typing import Any

import streamlit as st

from services.dividend_timing import style_dividend_timing_dataframe


def render_dividend_timing_dataframe(
    df: Any,
    *,
    table_key: str,
    on_select: bool = True,
) -> Any:
    """Show a dividend table with row colors by timing (no severity column)."""
    if df is None or df.empty:
        return None

    styled = style_dividend_timing_dataframe(df)
    column_config = {}
    if "Ticker" in df.columns:
        column_config["Ticker"] = st.column_config.TextColumn(pinned=True)
    if "Ex-Date" in df.columns:
        column_config["Ex-Date"] = st.column_config.DateColumn(format="YYYY-MM-DD")
    if "Pay Date" in df.columns:
        column_config["Pay Date"] = st.column_config.DateColumn(format="YYYY-MM-DD")
    if "Per Share" in df.columns:
        column_config["Per Share"] = st.column_config.NumberColumn(
            "Gross / share (USD)", format="$%.4f"
        )
    if "Shares" in df.columns:
        column_config["Shares"] = st.column_config.NumberColumn(format="%.4f")
    if "Gross USD" in df.columns:
        column_config["Gross USD"] = st.column_config.NumberColumn(format="$%.2f")
    if "Net USD" in df.columns:
        column_config["Net USD"] = st.column_config.NumberColumn(
            format="$%.2f", help="After withholding. Net for pending IBKR accruals is estimated."
        )

    return st.dataframe(
        styled,
        width="stretch",
        hide_index=True,
        key=table_key,
        column_config=column_config,
        on_select="rerun" if on_select else "ignore",
        selection_mode="single-row",
    )


def dividend_timing_legend(*, selectable: bool = False) -> None:
    text = "Posted cash has a broker receipt. Net amounts for pending IBKR accruals are estimates."
    if selectable:
        text += " Select a payment to open the holding."
    st.caption(text)
