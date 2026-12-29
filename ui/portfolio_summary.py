"""Holdings summary strip — total value, day change, unrealized P/L."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import streamlit as st

from services.portfolio_context import create_portfolio_context
from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_holdings_summary import HoldingsSummary, compute_holdings_summary
from services.sector_exposure import holding_dividend_note
from ui.design_system import (
    render_dividend_focus_panel,
    render_home_panel,
    render_metric_strip,
    render_section_header,
)

if TYPE_CHECKING:
    from services.portfolio_month_dividends import CurrentMonthPaidDividends


def _format_delta(value: float | None, pct: float | None) -> str:
    if value is None:
        return "Reload live data for today's move"
    if pct is not None:
        return f"{pct:+.2f}%"
    return f"${value:+,.2f}"


@dataclass(frozen=True)
class PortfolioHealthSnapshot:
    """Compact health figures already computed on portfolio rows."""

    sectors: tuple[tuple[str, float], ...]
    largest_positions: tuple[tuple[str, float], ...]
    income_leaders: tuple[tuple[str, float], ...]
    unpriced: tuple[str, ...]
    stale_prices: tuple[str, ...]


def _top_weights(
    rows: list[PortfolioDetailRow],
    attr: str,
    *,
    limit: int = 3,
) -> tuple[tuple[str, float], ...]:
    ranked: list[tuple[str, float]] = []
    for row in rows:
        weight = getattr(row, attr, None)
        if weight is None or weight <= 0:
            continue
        ranked.append((row.ticker, float(weight)))
    ranked.sort(key=lambda item: item[1], reverse=True)
    return tuple(ranked[:limit])


def build_portfolio_health(rows: list[PortfolioDetailRow]) -> PortfolioHealthSnapshot:
    """Sector weights, concentration, and missing prices. No new valuation math."""
    from services.portfolio_allocation_service import (
        PortfolioAllocationService,
        unpriced_tickers,
    )

    sectors: list[tuple[str, float]] = []
    frame = PortfolioAllocationService().sector_allocation(rows)
    if not frame.empty:
        for record in frame.head(6).itertuples(index=False):
            sectors.append((str(record[0]), float(record[2])))
    stale = tuple(row.ticker for row in rows if row.price_stale)
    return PortfolioHealthSnapshot(
        sectors=tuple(sectors),
        largest_positions=_top_weights(rows, "weight_pct"),
        income_leaders=_top_weights(rows, "income_weight_pct"),
        unpriced=tuple(unpriced_tickers(rows)),
        stale_prices=stale,
    )


def render_portfolio_health(rows: list[PortfolioDetailRow]) -> None:
    """Show data gaps and projected income concentration on Home."""
    if not rows:
        return
    health = build_portfolio_health(rows)
    render_section_header(
        "Portfolio health", "Allocation, income concentration, and dividend sustainability."
    )
    missing_income = [
        row.ticker
        for row in rows
        if row.annual_income is None and holding_dividend_note(row) is None
    ]
    if health.unpriced or missing_income:
        st.warning(
            "Summary totals use available data and may be incomplete. "
            f"Missing market values: {', '.join(health.unpriced) or 'None'}. "
            f"Missing income estimates: {', '.join(missing_income) or 'None'}."
        )
    if health.stale_prices:
        st.info("Cached prices are stale for " + ", ".join(health.stale_prices))
    if health.income_leaders:
        income = " · ".join(f"{ticker} {weight:.1f}%" for ticker, weight in health.income_leaders)
        st.caption("Projected income concentration: " + income)


def _projected_annual_income(rows: list[PortfolioDetailRow]) -> float:
    return sum(row.annual_income or 0.0 for row in rows)


def _month_dividend_card(
    month_paid: CurrentMonthPaidDividends | None,
) -> tuple[str, str, str, bool]:
    label = "Dividends this month"
    if month_paid is None:
        return label, "—", "Payment data unavailable", True
    if not month_paid.payer_count:
        return label, f"${month_paid.gross_usd:,.2f}", "No payments recorded", True

    basis = "Gross estimate" if month_paid.net_is_estimate else "Gross received"
    hint = f"{basis} {month_paid.through_label}"
    if month_paid.net_usd is not None:
        net_label = "Est. net" if month_paid.net_is_estimate else "Net"
        hint += f" · {net_label} ${month_paid.net_usd:,.2f}"
    return label, f"${month_paid.gross_usd:,.2f}", hint, True


def render_dividend_focus_block(
    rows: list[PortfolioDetailRow],
    *,
    month_paid: CurrentMonthPaidDividends | None = None,
    show_annual_income: bool = True,
) -> None:
    """Top-of-page strip highlighting dividend income metrics investors care about most."""
    if not rows and month_paid is None:
        return

    total_annual = _projected_annual_income(rows)
    total_value = sum(row.current_value or 0.0 for row in rows)
    portfolio_yield = (
        (total_annual / total_value * 100) if total_value > 0 and total_annual > 0 else None
    )

    metrics: list[tuple[str, str, str, bool]] = []
    if month_paid is not None:
        metrics.append(_month_dividend_card(month_paid))
    if show_annual_income:
        metrics.append(
            (
                "Est. annual income",
                f"${total_annual:,.2f}" if total_annual else "—",
                "Annual dividend per share × shares held",
                True,
            )
        )
    metrics.extend(
        [
            (
                "Est. monthly average",
                f"${total_annual / 12:,.2f}" if total_annual else "—",
                "Estimated annual income ÷ 12",
                True,
            ),
            (
                "Portfolio yield",
                f"{portfolio_yield:.2f}%" if portfolio_yield is not None else "—",
                "Income ÷ portfolio value",
                True,
            ),
        ]
    )
    render_dividend_focus_panel(
        "Dividend outlook" if month_paid is None else "Dividend income at a glance",
        "Estimates for the positions you hold",
        metrics,
    )

    ranked = sorted(rows, key=lambda row: row.annual_income or 0.0, reverse=True)
    chips = [
        (
            row.ticker,
            f"${row.annual_income:,.0f}/yr"
            + (
                f" · {row.dividend_yield_pct:.1f}%"
                if getattr(row, "dividend_yield_pct", None) is not None
                else ""
            ),
        )
        for row in ranked[:5]
        if row.annual_income
    ]
    if chips:
        st.caption("Top income contributors — click to open analysis")
        nav = [symbol for symbol, _detail in chips]
        cols = st.columns(min(len(chips), 5))
        for index, (symbol, detail) in enumerate(chips):
            with cols[index]:
                if st.button(
                    f"{symbol} · {detail}",
                    key=f"home_income_chip_{symbol}",
                    use_container_width=True,
                ):
                    from ui.portfolio_home import set_holding_selection

                    set_holding_selection(symbol, nav_tickers=nav)


def render_holdings_summary(
    rows: list[PortfolioDetailRow],
    *,
    month_paid: CurrentMonthPaidDividends | None = None,
) -> None:
    """Show the essential investing figures from the current portfolio snapshot."""
    summary: HoldingsSummary = compute_holdings_summary(rows)
    total_annual = _projected_annual_income(rows)
    cards = [
        (
            "Portfolio value",
            f"${summary.total_value_usd:,.2f}"
            if summary.positions > len(summary.unpriced_symbols)
            else "—",
            f"{summary.positions} open positions · excludes cash",
            True,
        ),
        (
            "Unrealized P/L",
            f"${summary.unrealized_gl_usd:+,.2f}" if summary.unrealized_gl_usd is not None else "—",
            _format_delta(summary.unrealized_gl_usd, summary.unrealized_gl_pct)
            if summary.unrealized_gl_usd is not None
            else "No current prices",
            True,
        ),
        _month_dividend_card(month_paid),
        (
            "Est. annual dividends",
            f"${total_annual:,.2f}" if total_annual else "—",
            "Projected over 12 months",
            True,
        ),
    ]
    render_home_panel("Key figures", "USD · open holdings", cards)
    if summary.day_change_usd is not None:
        day_pct = f" ({summary.day_change_pct:+.2f}%)" if summary.day_change_pct is not None else ""
        st.caption(f"Day change ${summary.day_change_usd:+,.2f}{day_pct} vs previous close")
    if summary.unpriced_symbols:
        st.caption(
            "Market value and unrealized P/L include priced holdings. Awaiting prices for "
            + ", ".join(summary.unpriced_symbols)
        )


def render_recorded_results() -> None:
    """Keep imported cash and closed trades separate from the open-position snapshot."""
    ctx = create_portfolio_context()
    posted_dividends = ctx.receipts.monthly_net_totals(through=date.today())
    sales = ctx.journal_service.summarize_realized_sales()
    cards = []
    if posted_dividends:
        cards.append(
            (
                "Net dividends received",
                f"${sum(posted_dividends.values()):,.2f}",
                "Posted cash after withholding · all imported dates",
                True,
            )
        )
    sale_coverage = (
        (sales.reported_lots, "IBKR-reported"),
        (sales.estimated_lots, "FIFO estimates"),
        (sales.estimates_using_opening_balance, "using estimated opening balances"),
        (sales.incomplete_lots, "with incomplete data"),
    )
    sale_hint = " · ".join(f"{count} {label}" for count, label in sale_coverage if count)
    if sale_hint:
        sale_pnl = sales.pnl_usd
        value = (
            f"{'-' if sale_pnl < 0 else '+'}${abs(sale_pnl):,.2f}" if sale_pnl is not None else "—"
        )
        cards.append(("Realized sales P/L", value, sale_hint, True))

    if cards:
        with st.expander("Recorded dividends and realized sales"):
            render_metric_strip(cards)
