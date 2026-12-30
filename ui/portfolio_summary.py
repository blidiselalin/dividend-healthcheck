"""Holdings summary strip — total value, day change, unrealized P/L."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

import streamlit as st

from services.portfolio_context import create_portfolio_context
from services.portfolio_details_service import PortfolioDetailRow
from services.portfolio_holdings_summary import HoldingsSummary, compute_holdings_summary
from services.portfolio_position_table import missing_dividend_estimate
from ui.design_system import (
    render_dividend_focus_panel,
    render_metric_grid,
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
    """Surface concentration and the data gaps that affect the headline figures."""
    if not rows:
        return
    health = build_portfolio_health(rows)
    if health.sectors and not health.unpriced:
        sector, sector_weight = health.sectors[0]
        concentration = f"Largest allocation {sector} {sector_weight:.1f}%"
        if health.largest_positions:
            symbol, position_weight = health.largest_positions[0]
            concentration = f"Largest holding {symbol} {position_weight:.1f}% · {concentration}"
        st.caption(f"{concentration} · Share of holdings value")

    missing_income = [row.ticker for row in rows if missing_dividend_estimate(row)]
    gaps = [
        f"{len(tickers)} {label}{'s' if len(tickers) != 1 else ''}"
        for label, tickers in (
            ("missing price", health.unpriced),
            ("missing dividend estimate", missing_income),
            ("stale price", health.stale_prices),
        )
        if tickers
    ]
    if not gaps:
        return
    with st.expander("Data quality · " + " · ".join(gaps)):
        if health.unpriced or missing_income:
            st.warning("Summary totals use available data and may be incomplete.")
        if health.unpriced:
            st.write("Missing market values: " + ", ".join(health.unpriced))
        if missing_income:
            st.write("Missing income estimates: " + ", ".join(missing_income))
        if health.stale_prices:
            st.info("Cached prices are stale for " + ", ".join(health.stale_prices))


def _projected_annual_income(rows: list[PortfolioDetailRow]) -> float | None:
    estimates = [row.annual_income for row in rows if row.annual_income is not None]
    return sum(estimates) if estimates else None


def _render_current_month_dividends(month_paid: CurrentMonthPaidDividends | None) -> None:
    if month_paid is None:
        return
    if not month_paid.payer_count:
        detail = f"No posted dividend receipts for {month_paid.month_label}"
    else:
        label = (
            f"Estimated dividends {month_paid.through_label}"
            if month_paid.net_is_estimate
            else f"Posted dividends · {month_paid.month_label}"
        )
        detail = f"{label} · **${month_paid.gross_usd:,.2f} gross**"
        if month_paid.net_usd is not None:
            basis = "est. net" if month_paid.net_is_estimate else "net"
            detail += f" · **${month_paid.net_usd:,.2f} {basis}**"
        detail += " · USD"
    detail += " · Open holdings"
    if month_paid.statement_label:
        detail += f" · {month_paid.statement_label}"
    st.caption(detail)
    pending = []
    if month_paid.pending_broker_gross_usd is not None:
        pending.append(
            f"Pending IBKR · {month_paid.month_label} · **${month_paid.pending_broker_gross_usd:,.2f} gross USD**"
        )
    if month_paid.next_broker_payment_date is not None:
        pending.append(f"Next IBKR payment on file {month_paid.next_broker_payment_date:%d %b %Y}")
    if pending:
        st.caption(" · ".join(pending))


def render_dividend_focus_block(
    rows: list[PortfolioDetailRow],
    *,
    month_paid: CurrentMonthPaidDividends | None = None,
) -> None:
    """Top-of-page strip highlighting dividend income metrics investors care about most."""
    if not rows and month_paid is None:
        return

    total_annual = _projected_annual_income(rows)
    priced_rows = [row for row in rows if row.current_value is not None]
    priced_income = _projected_annual_income(priced_rows)
    priced_value = sum(row.current_value or 0.0 for row in priced_rows)
    portfolio_yield = (
        priced_income / priced_value * 100
        if priced_value > 0 and priced_income is not None
        else None
    )
    costed_rows = [row for row in rows if row.acquisition_value > 0]
    costed_income = _projected_annual_income(costed_rows)
    yield_on_cost = (
        100 * costed_income / sum(row.acquisition_value for row in costed_rows)
        if costed_income is not None
        else None
    )

    render_dividend_focus_panel(
        "Dividend outlook",
        "Gross USD from available market dividend rates and current shares",
        [
            (
                "Est. annual dividends",
                f"${total_annual:,.2f}" if total_annual is not None else "—",
                "Annual payout rate × current shares",
                True,
            ),
            (
                "Est. monthly average",
                f"${total_annual / 12:,.2f}" if total_annual is not None else "—",
                "Annual estimate ÷ 12",
                True,
            ),
            (
                "Est. yield on priced holdings",
                f"{portfolio_yield:.2f}%" if portfolio_yield is not None else "—",
                "Available annual estimates ÷ value of priced holdings",
                True,
            ),
            (
                "Est. yield on cost",
                f"{yield_on_cost:.2f}%" if yield_on_cost is not None else "—",
                "Available annual estimates ÷ known acquisition costs",
                False,
            ),
        ],
    )
    _render_current_month_dividends(month_paid)
    render_income_contributors(rows)


def render_income_contributors(rows: list[PortfolioDetailRow]) -> None:
    """Keep the largest income positions available as direct holding links."""
    ranked = sorted(rows, key=lambda row: row.annual_income or 0.0, reverse=True)
    chips = [
        (
            row.ticker,
            f"${row.annual_income:,.2f}/yr"
            + (
                f" · {row.income_weight_pct:.1f}%"
                if getattr(row, "income_weight_pct", None) is not None
                else ""
            ),
        )
        for row in ranked[:5]
        if row.annual_income
    ]
    if chips:
        st.caption("Top income contributors · annual gross USD and share of estimated income")
        nav = [symbol for symbol, _detail in chips]
        cols = st.columns(min(len(chips), 5))
        for index, (symbol, detail) in enumerate(chips):
            with cols[index]:
                if st.button(
                    f"{symbol} · {detail}",
                    key=f"home_income_chip_{symbol}",
                    width="stretch",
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
    position_label = "position" if summary.positions == 1 else "positions"
    priced = summary.positions - len(summary.unpriced_symbols)
    coverage = f" · {priced} priced" if priced < summary.positions else ""
    render_metric_grid(
        [
            (
                "Holdings value",
                f"${summary.total_value_usd:,.2f}" if priced else "—",
                f"USD · {summary.positions} open {position_label}{coverage} · excludes cash",
                True,
            ),
            (
                "Unrealized gain / loss",
                f"${summary.unrealized_gl_usd:+,.2f}"
                if summary.unrealized_gl_usd is not None
                else "—",
                f"{_format_delta(summary.unrealized_gl_usd, summary.unrealized_gl_pct)} vs cost basis{coverage}"
                if summary.unrealized_gl_pct is not None
                else "USD · priced holdings",
                False,
            ),
            (
                "Est. annual dividends",
                f"${total_annual:,.2f}" if total_annual is not None else "—",
                "Gross USD · current shares and available rates",
                False,
            ),
        ]
    )
    _render_current_month_dividends(month_paid)
    if summary.day_change_usd is not None:
        day_pct = f" ({summary.day_change_pct:+.2f}%)" if summary.day_change_pct is not None else ""
        coverage = (
            f" · {summary.day_change_positions} of {summary.positions} holdings"
            if summary.day_change_positions != summary.positions
            else ""
        )
        st.caption(
            f"Day change ${summary.day_change_usd:+,.2f}{day_pct} vs previous close{coverage}"
        )
    else:
        st.caption("Day change unavailable · Current quotes with a previous close are needed")


def render_recorded_results() -> None:
    """Keep imported cash and closed trades separate from the open-position snapshot."""
    ctx = create_portfolio_context()
    posted_dividends = ctx.receipts.monthly_net_totals(through=date.today())
    sales = ctx.journal_service.summarize_realized_sales()
    cards = []
    if posted_dividends:
        cards.append(
            (
                "Posted net dividends",
                f"${sum(posted_dividends.values()):,.2f}",
                "USD after withholding · all imported holdings and dates",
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
        render_section_header("Recorded dividends and realized sales")
        render_metric_strip(cards)
