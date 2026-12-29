"""
Invalidate Streamlit caches and reload portfolio session state after data changes.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Callable

import streamlit as st

from services.deferred_startup import schedule_portfolio_refresh
from services.portfolio_management_service import SECTION_KEYS

SectionKey = str


def invalidate_section_caches(sections: Iterable[SectionKey]) -> None:
    """Clear cached data for the given portfolio tabs (or 'all')."""
    wanted: set[str] = set(sections)
    if "all" in wanted:
        wanted = set(SECTION_KEYS)

    if wanted & {"dividend_growth", "all"}:
        from ui.portfolio_details_view import _load_dividend_growth

        _load_dividend_growth.clear()


def schedule_portfolio_reload(
    *,
    live_prices: bool = False,
    sections: Iterable[SectionKey] | None = None,
) -> None:
    """Queue a non-blocking portfolio reload (library or live prices)."""
    if sections:
        invalidate_section_caches(sections)
    else:
        invalidate_section_caches(["all"])

    schedule_portfolio_refresh(live_prices=live_prices)


def make_section_refresher(section: SectionKey) -> Callable[[], None]:
    """Return a callback for per-tab Update buttons."""

    def _refresh() -> None:
        needs_full_reload = section in {
            "dashboard",
            "dividends",
            "holdings",
            "all",
        }
        if needs_full_reload:
            schedule_portfolio_reload(live_prices=True, sections=["all"])
        else:
            invalidate_section_caches([section, "all"])
        st.rerun()

    return _refresh
