"""
Clear Dividend Risk UI — holding evidence (PR 2) and portfolio summary (PR 3).

Educational / evidence-only — no buy, sell, or hold recommendations.
Assessment is computed from already-loaded library data (no external API calls).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from html import escape
from typing import TYPE_CHECKING, Any

from services.clear_dividend_risk import (
    ALERT_COMPANY_INCOME_CONCENTRATION,
    ALERT_SECTOR_INCOME_CONCENTRATION,
    EARNINGS_PAYOUT_HIGH_MIN_PCT,
    METHODOLOGY_VERSION,
    MIN_DIVIDEND_GROWTH_YEARS,
    SIGNAL_DIVIDEND_CUT_MAJOR,
    SIGNAL_YIELD_CHANNEL_ZONE,
    SIGNAL_YIELD_TRAP,
    ConcentrationLevel,
    ConfidenceLevel,
    DividendGrowthStreak,
    DividendRiskAlert,
    DividendRiskEvidence,
    HoldingDividendRiskAssessment,
    PortfolioDividendIncomeRisk,
    PortfolioHoldingIncomeInput,
    RiskLevel,
    RiskSignal,
    SecurityType,
    assess_holding_dividend_risk,
    assess_holdings_dividend_risk,
    assess_portfolio_dividend_income_risk,
    build_high_value_dividend_risk_alerts,
    dividend_growth_streak,
    dividend_history_alerts,
    evidence_from_stock_data,
    evidence_from_stock_document,
    load_risk_documents,
    with_yield_channel,
)
from services.company_risk import CompanyRiskAlert, assess_company_risk
from services.portfolio_news_alerts import (
    HoldingNewsAlert,
    PortfolioNewsScan,
    PriceDropAlert,
    is_recent_news_article,
    material_price_drops,
)
from ui.session_keys import PORTFOLIO_NEWS_SCAN_KEY

if TYPE_CHECKING:
    from streamlit.delta_generator import DeltaGenerator

DISCLAIMER = (
    "Dividend sustainability is an educational research indicator based on "
    "available coverage and dividend-history evidence. It is not financial advice "
    "and does not recommend buying, selling, or holding any security."
)

_CONFIDENCE_LABELS = {
    ConfidenceLevel.HIGH: "High",
    ConfidenceLevel.MEDIUM: "Medium",
    ConfidenceLevel.LOW: "Low",
}


def confidence_label(level: ConfidenceLevel) -> str:
    return _CONFIDENCE_LABELS.get(level, level.value.title())


def format_as_of(value: date | None) -> str:
    if value is None:
        return "Not available"
    return value.strftime("%B %d, %Y")


def assess_holding_for_ui(
    *,
    symbol: str,
    stock: Any | None = None,
    vector_doc: Any | None = None,
    yield_channel: Any | None = None,
    today: date | None = None,
) -> HoldingDividendRiskAssessment:
    """Build evidence from preloaded document/stock/yield channel and assess once."""
    symbol_u = (symbol or getattr(stock, "symbol", "") or "").upper()
    if vector_doc is not None:
        evidence = evidence_from_stock_document(vector_doc)
    elif stock is not None:
        evidence = evidence_from_stock_data(stock)
    else:
        evidence = DividendRiskEvidence(
            symbol=symbol_u or "UNKNOWN",
            security_type=SecurityType.UNKNOWN,
        )
    if evidence.symbol and evidence.symbol != symbol_u and symbol_u:
        # Keep caller symbol authoritative for UI keys.
        from dataclasses import replace

        evidence = replace(evidence, symbol=symbol_u)
    if yield_channel is None:
        import streamlit as st

        cached = st.session_state.get("portfolio_yield_cache") or {}
        if isinstance(cached, dict):
            yield_channel = cached.get(symbol_u)
    return assess_holding_dividend_risk(
        with_yield_channel(evidence, yield_channel),
        today=today,
    )


def primary_signal_messages(
    assessment: HoldingDividendRiskAssessment,
    *,
    limit: int = 3,
) -> tuple[str, ...]:
    actionable = [
        signal.message
        for signal in assessment.risk_signals
        if signal.severity in {"high", "monitor"}
    ]
    if actionable:
        return tuple(actionable[:limit])
    if assessment.summary:
        return (assessment.summary,)
    return ()


def evidence_table_rows(
    assessment: HoldingDividendRiskAssessment,
) -> list[tuple[str, str]]:
    """Rows for the Review evidence expander (What / Evidence)."""
    rows: list[tuple[str, str]] = [
        ("Dividend sustainability", assessment.risk_label),
        ("Data confidence", confidence_label(assessment.confidence)),
        ("As of", format_as_of(assessment.data_as_of)),
        ("Methodology", f"Clear Dividend Risk {assessment.methodology_version}"),
    ]
    if assessment.source_names:
        rows.append(("Sources", ", ".join(assessment.source_names)))

    for signal in assessment.risk_signals:
        detail = signal.message
        if signal.threshold_description:
            detail = f"{detail} (threshold: {signal.threshold_description})"
        if signal.observed_value is not None:
            detail = f"{detail} · observed={signal.observed_value}"
        rows.append((f"Signal · {signal.severity.title()}", detail))

    observed = assessment.observed_values or {}
    for key in (
        "fcf_payout_ratio",
        "earnings_payout_ratio",
        "dividend_coverage",
        "dividend_yield",
        "yield_channel_zone",
        "yield_channel_percentile",
        "yield_channel_current",
        "yield_channel_median",
        "debt_to_ebitda",
        "debt_to_equity",
        "interest_coverage",
        "dividend_cagr_3y",
        "annual_dividend",
        "affo_payout_ratio",
        "ffo_payout_ratio",
        "security_type",
        "hard_monitor_signal_count",
    ):
        value = observed.get(key)
        if value is None or value == []:
            continue
        rows.append((f"Observed · {key}", str(value)))

    if assessment.missing_fields:
        rows.append(("Missing data", ", ".join(assessment.missing_fields)))

    return rows


def resolve_estimated_annual_income(
    symbol: str,
    *,
    estimated_annual_income: float | None = None,
    portfolio_rows: Sequence[Any] | None = None,
) -> float | None:
    if estimated_annual_income is not None:
        return float(estimated_annual_income)
    if not portfolio_rows:
        return None
    symbol_u = symbol.upper()
    for row in portfolio_rows:
        ticker = str(getattr(row, "ticker", "") or "").upper()
        if ticker != symbol_u:
            continue
        income = getattr(row, "annual_income", None)
        if income is None:
            return None
        return float(income)
    return None


def format_income(amount: float | None) -> str:
    if amount is None:
        return "Not available"
    return f"${amount:,.2f}"


def _render_evidence_expander(
    assessment: HoldingDividendRiskAssessment,
    *,
    key_suffix: str,
) -> None:
    import pandas as pd
    import streamlit as st

    rows = evidence_table_rows(assessment)
    with st.expander("Review evidence", expanded=False):
        st.caption(
            "Evidence used for this sustainability assessment. "
            "Verify sources and dates before drawing conclusions."
        )
        if not rows:
            st.info("No evidence rows available.")
            return
        frame = pd.DataFrame(rows, columns=["What", "Evidence"])
        st.dataframe(
            frame,
            width="stretch",
            hide_index=True,
            column_config={
                "What": st.column_config.TextColumn(width="medium"),
                "Evidence": st.column_config.TextColumn(width="large"),
            },
            key=f"clear_dividend_risk_evidence_{key_suffix}",
        )


def render_holding_clear_dividend_risk(
    symbol: str,
    *,
    stock: Any | None = None,
    vector_doc: Any | None = None,
    yield_channel: Any | None = None,
    estimated_annual_income: float | None = None,
    assessment: HoldingDividendRiskAssessment | None = None,
    show_income: bool = True,
) -> HoldingDividendRiskAssessment:
    """
    Render dividend sustainability status, confidence, signals, and evidence.

    Returns the assessment so callers can reuse it in the same render pass.
    """
    import streamlit as st

    from ui.design_system import (
        render_disclaimer_banner,
        render_health_panel,
        render_metric_grid,
        render_status_badge,
    )

    symbol_u = (symbol or "").upper()
    result = assessment or assess_holding_for_ui(
        symbol=symbol_u,
        stock=stock,
        vector_doc=vector_doc,
        yield_channel=yield_channel,
    )

    portfolio_rows = st.session_state.get("portfolio_details_rows")
    income = resolve_estimated_annual_income(
        symbol_u,
        estimated_annual_income=estimated_annual_income,
        portfolio_rows=portfolio_rows if isinstance(portfolio_rows, list) else None,
    )

    reasons = primary_signal_messages(result)
    render_health_panel(
        result.risk_label,
        reasons,
        title="Dividend sustainability",
    )

    badge_cols = st.columns([1, 1, 2])
    with badge_cols[0]:
        st.caption("Status")
        render_status_badge(result.risk_label)
    with badge_cols[1]:
        st.caption("Data confidence")
        render_status_badge(confidence_label(result.confidence))
    with badge_cols[2]:
        st.caption(f"As of: {format_as_of(result.data_as_of)}")
        st.caption(f"Methodology: Clear Dividend Risk {result.methodology_version}")

    metric_items: list[tuple[str, str, str] | tuple[str, str, str, bool]] = []
    if show_income:
        metric_items.append(
            (
                "Est. annual dividends for this holding",
                format_income(income),
                "Gross USD · current shares × annual dividend rate",
                True,
            )
        )
    observed = result.observed_values or {}
    if observed.get("security_type") == SecurityType.REIT.value:
        affo = observed.get("affo_payout_ratio")
        metric_items.append(
            (
                "AFFO / FFO payout",
                _fmt_pct(affo if affo is not None else observed.get("ffo_payout_ratio")),
                "Dividend coverage based on reported REIT funds from operations",
                False,
            )
        )
    elif observed.get("security_type") != SecurityType.BANK_INSURER.value:
        metric_items.append(
            (
                "FCF payout",
                _fmt_pct(observed.get("fcf_payout_ratio")),
                "A single cash-flow shortfall needs corroborating evidence for High",
                False,
            )
        )
    metric_items.extend(
        [
            (
                "Earnings payout",
                _fmt_pct(observed.get("earnings_payout_ratio")),
                f"Above {EARNINGS_PAYOUT_HIGH_MIN_PCT:.0f}% signals an earnings shortfall",
                False,
            ),
            (
                "Yield channel",
                str(observed.get("yield_channel_zone") or "—"),
                (
                    f"Weiss zone · pctl {_fmt_pct(observed.get('yield_channel_percentile'), suffix='')}"
                    if observed.get("yield_channel_percentile") is not None
                    else "Weiss historical yield bands"
                ),
                False,
            ),
            (
                "Channel yield",
                _fmt_pct(observed.get("yield_channel_current") or observed.get("dividend_yield")),
                (
                    f"Median {_fmt_pct(observed.get('yield_channel_median'))}"
                    if observed.get("yield_channel_median") is not None
                    else "Current vs history"
                ),
                False,
            ),
            (
                "Debt / EBITDA",
                _fmt_ratio(observed.get("debt_to_ebitda")),
                "Soft context — not automatic High",
                False,
            ),
            (
                "Interest coverage",
                _fmt_ratio(observed.get("interest_coverage")),
                "Soft context — not automatic High",
                False,
            ),
        ]
    )
    if reasons:
        metric_items.append(
            (
                "Main signal",
                reasons[0][:80] + ("…" if len(reasons[0]) > 80 else ""),
                "Why this holding is flagged",
                False,
            )
        )
    if metric_items:
        render_metric_grid(metric_items)

    if len(reasons) > 1:
        st.markdown("**Why this is flagged**")
        for message in reasons:
            st.markdown(f"- {message}")

    _render_yield_history(result)
    if vector_doc is not None and (company_risk := assess_company_risk(vector_doc)) is not None:
        with st.expander("Reported company risks"):
            _render_company_alert(company_risk)
    _render_evidence_expander(result, key_suffix=symbol_u or "unknown")
    render_disclaimer_banner(DISCLAIMER)
    return result


_SEVERITY_ORDER = {
    RiskLevel.HIGH_OBSERVED_RISK: 0,
    RiskLevel.MONITOR: 1,
    RiskLevel.INSUFFICIENT_DATA: 2,
    RiskLevel.SPECIAL_ANALYSIS_REQUIRED: 3,
    RiskLevel.LOWER_OBSERVED_RISK: 4,
}

_CONCENTRATION_LABELS = {
    ConcentrationLevel.NONE: "Diversified",
    ConcentrationLevel.MONITOR: "Monitor concentration",
    ConcentrationLevel.HIGH: "High concentration",
}


@dataclass(frozen=True)
class PortfolioClearRiskTableRow:
    symbol: str
    company: str
    estimated_annual_income: float
    income_share_pct: float
    sustainability_status: str
    confidence: str
    main_signal: str
    yield_channel_zone: str
    fcf_payout_pct: float | None
    earnings_payout_pct: float | None
    dividend_yield_pct: float | None
    debt_to_ebitda: float | None
    data_as_of: str
    action: str
    assessment: HoldingDividendRiskAssessment


@dataclass(frozen=True)
class HoldingDividendAlerts:
    symbol: str
    alerts: tuple[DividendRiskAlert, ...]


@dataclass(frozen=True)
class PortfolioClearRiskView:
    portfolio: PortfolioDividendIncomeRisk
    table_rows: tuple[PortfolioClearRiskTableRow, ...]
    assessments: dict[str, HoldingDividendRiskAssessment]
    alerts: tuple[DividendRiskAlert, ...] = ()
    history_alerts: tuple[HoldingDividendAlerts, ...] = ()
    dividend_growers: tuple[DividendGrowthStreak, ...] = ()
    price_alerts: dict[str, tuple[PriceDropAlert, ...]] = field(default_factory=dict)
    company_alerts: dict[str, CompanyRiskAlert] = field(default_factory=dict)
    priority_by_symbol: dict[str, str] = field(default_factory=dict)


def _history_alert_priority(alert: DividendRiskAlert) -> tuple[int, float]:
    if alert.code == "ALERT_DIVIDEND_REDUCTION":
        return (0 if alert.severity == "high" else 1, alert.observed_value or 0.0)
    return (
        {
            "ALERT_DIVIDEND_HISTORY_OVERDUE": 2,
            "ALERT_DIVIDEND_NO_ANNUAL_INCREASE": 3,
            "ALERT_DIVIDEND_GROWTH_SLOWED": 4,
        }.get(alert.code, 5),
        0.0,
    )


def concentration_label(level: ConcentrationLevel) -> str:
    return _CONCENTRATION_LABELS.get(level, level.value)


def _fmt_pct(value: Any, *, suffix: str = "%") -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.1f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _fmt_ratio(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.1f}x"
    except (TypeError, ValueError):
        return "—"


def _observed_float(assessment: HoldingDividendRiskAssessment, key: str) -> float | None:
    value = (assessment.observed_values or {}).get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _lookup_cached(mapping: Mapping[str, Any] | None, symbol: str) -> Any | None:
    if not mapping:
        return None
    return mapping.get(symbol) or mapping.get(symbol.upper()) or mapping.get(symbol.lower())


def build_portfolio_clear_dividend_risk(
    rows: Sequence[Any],
    *,
    vector_docs: Mapping[str, Any] | None = None,
    stock_by_symbol: Mapping[str, Any] | None = None,
    yield_channels: Mapping[str, Any] | None = None,
    open_symbols: set[str] | None = None,
    today: date | None = None,
) -> PortfolioClearRiskView:
    """
    Batch-assess holdings from preloaded caches (one pass, no I/O).

    Prefer vector documents for dividend-history cut detection.
    Yield channels (Weiss) refine absolute yield into value vs trap context.
    """
    row_by_symbol: dict[str, Any] = {}
    for row in rows:
        symbol = str(getattr(row, "ticker", "") or "").strip().upper()
        if not symbol or (open_symbols is not None and symbol not in open_symbols):
            continue
        if getattr(row, "shares", None) is not None and float(row.shares) <= 0:
            continue
        row_by_symbol[symbol] = row
    symbols = list(row_by_symbol)

    # Prefer batch-loaded market documents — never reconstruct evidence from UI rows.
    cached_docs = {
        symbol: doc
        for symbol in symbols
        if (doc := _lookup_cached(vector_docs, symbol)) is not None
    }
    documents = load_risk_documents(symbols, documents=cached_docs)
    evidence_by_symbol = {
        symbol: evidence_from_stock_document(doc) for symbol, doc in documents.items()
    }
    price_alerts = {
        symbol: drops
        for symbol, doc in documents.items()
        if (drops := material_price_drops(getattr(doc, "price_history", None) or (), today=today))
    }
    company_alerts = {
        symbol: alert
        for symbol, doc in documents.items()
        if (alert := assess_company_risk(doc, today=today)) is not None
    }
    for symbol in symbols:
        if symbol in evidence_by_symbol:
            continue
        stock = _lookup_cached(stock_by_symbol, symbol)
        if stock is not None:
            evidence_by_symbol[symbol] = evidence_from_stock_data(stock)
        else:
            evidence_by_symbol[symbol] = DividendRiskEvidence(
                symbol=symbol,
                security_type=SecurityType.UNKNOWN,
                sector=getattr(row_by_symbol[symbol], "sector", None),
            )

    assessments = assess_holdings_dividend_risk(
        evidence_by_symbol,
        today=today,
        yield_channels=yield_channels,
    )
    inputs: list[PortfolioHoldingIncomeInput] = []
    for symbol, row in row_by_symbol.items():
        if symbol not in assessments:
            continue
        inputs.append(
            PortfolioHoldingIncomeInput(
                symbol=symbol,
                estimated_annual_income=float(getattr(row, "annual_income", 0.0) or 0.0),
                sector=getattr(row, "sector", None),
                assessment=assessments[symbol],
            )
        )

    portfolio = assess_portfolio_dividend_income_risk(inputs)
    total = portfolio.total_estimated_annual_income or 0.0
    table: list[PortfolioClearRiskTableRow] = []
    for item in inputs:
        assessment = item.assessment
        assert assessment is not None
        income = max(0.0, item.estimated_annual_income)
        share = (income / total * 100.0) if total > 0 else 0.0
        signals = primary_signal_messages(assessment, limit=1)
        zone = str((assessment.observed_values or {}).get("yield_channel_zone") or "—")
        table.append(
            PortfolioClearRiskTableRow(
                symbol=item.symbol,
                company=str(
                    getattr(row_by_symbol[item.symbol], "company", None) or item.symbol
                ).strip(),
                estimated_annual_income=income,
                income_share_pct=round(share, 1),
                sustainability_status=assessment.risk_label,
                confidence=confidence_label(assessment.confidence),
                main_signal=signals[0] if signals else assessment.summary,
                yield_channel_zone=zone,
                fcf_payout_pct=_observed_float(assessment, "fcf_payout_ratio"),
                earnings_payout_pct=_observed_float(assessment, "earnings_payout_ratio"),
                dividend_yield_pct=_observed_float(assessment, "yield_channel_current")
                or _observed_float(assessment, "dividend_yield"),
                debt_to_ebitda=_observed_float(assessment, "debt_to_ebitda"),
                data_as_of=format_as_of(assessment.data_as_of),
                action="Review evidence",
                assessment=assessment,
            )
        )

    table.sort(
        key=lambda row: (
            _SEVERITY_ORDER.get(row.assessment.risk_level, 9),
            -row.estimated_annual_income,
            row.symbol,
        )
    )
    alerts = build_high_value_dividend_risk_alerts(portfolio)
    history_alerts = [
        HoldingDividendAlerts(symbol, tuple(sorted(holding_alerts, key=_history_alert_priority)))
        for symbol, evidence in evidence_by_symbol.items()
        if (holding_alerts := dividend_history_alerts(evidence, today=today))
    ]
    history_alerts.sort(
        key=lambda holding: (*_history_alert_priority(holding.alerts[0]), holding.symbol)
    )
    growers = sorted(
        (
            replace(streak, symbol=symbol)
            for symbol, evidence in evidence_by_symbol.items()
            if (streak := dividend_growth_streak(evidence, today=today)) is not None
        ),
        key=lambda streak: (-streak.increase_years, -streak.year_over_year_pct, streak.symbol),
    )
    return PortfolioClearRiskView(
        portfolio=portfolio,
        table_rows=tuple(table),
        assessments=assessments,
        alerts=alerts,
        history_alerts=tuple(history_alerts),
        dividend_growers=tuple(growers),
        price_alerts=price_alerts,
        company_alerts=company_alerts,
    )


def portfolio_income_metric_items(
    portfolio: PortfolioDividendIncomeRisk,
) -> list[tuple[str, str, str] | tuple[str, str, str, bool]]:
    """Headline metrics for the Dividend income risk strip (keep high-level)."""
    items: list[tuple[str, str, str] | tuple[str, str, str, bool]] = [
        (
            "Est. annual dividends",
            format_income(portfolio.total_estimated_annual_income),
            "Gross USD · next 12 months · available rates",
            True,
        ),
        (
            "Est. annual dividends to review",
            format_income(portfolio.income_elevated_risk),
            f"Gross USD on Monitor or High · {portfolio.income_elevated_share_pct:.1f}% of estimates",
            True,
        ),
        (
            "Holdings to watch",
            (
                f"{portfolio.elevated_holdings_count} · "
                f"{portfolio.high_risk_holdings_count} high / "
                f"{portfolio.monitor_holdings_count} monitor"
            ),
            "Coverage or cut signals — review evidence",
            True,
        ),
    ]
    if portfolio.largest_income_contributor is not None:
        symbol, amount, share = portfolio.largest_income_contributor
        items.append(
            (
                "Largest income name",
                f"{symbol} · {share:.0f}%",
                f"{format_income(amount)} · {concentration_label(portfolio.company_concentration)}",
                False,
            )
        )
    return items


def elevated_holdings_for_display(
    table_rows: Sequence[PortfolioClearRiskTableRow],
    *,
    limit: int = 12,
) -> list[PortfolioClearRiskTableRow]:
    """High + Monitor holdings, already severity-sorted in the portfolio table."""
    elevated = [
        row
        for row in table_rows
        if row.assessment.risk_level in {RiskLevel.HIGH_OBSERVED_RISK, RiskLevel.MONITOR}
    ]
    return elevated[:limit]


def _status_chip_kind(level: RiskLevel) -> str:
    if level is RiskLevel.HIGH_OBSERVED_RISK:
        return "risky"
    if level is RiskLevel.MONITOR:
        return "watch"
    return "healthy"


def _watch_chip_items(
    table_rows: Sequence[PortfolioClearRiskTableRow],
) -> list[tuple[str, str, str]]:
    items: list[tuple[str, str, str]] = []
    for row in elevated_holdings_for_display(table_rows):
        signal = row.main_signal
        if len(signal) > 42:
            signal = signal[:41] + "…"
        detail = f"{row.sustainability_status} · {format_income(row.estimated_annual_income)}"
        if signal:
            detail = f"{detail} · {signal}"
        items.append((row.symbol, detail, _status_chip_kind(row.assessment.risk_level)))
    return items


def _render_watch_holding_buttons(
    items: list[tuple[str, str, str]],
    *,
    nav_tickers: list[str],
    key_prefix: str = "cdr_watch",
) -> None:
    """Clickable High/Monitor holdings — HTML chips alone are not interactive."""
    import streamlit as st

    from ui.portfolio_home import set_holding_selection

    if not items:
        return
    cols = st.columns(min(len(items), 4))
    for index, (symbol, detail, _kind) in enumerate(items):
        with cols[index % len(cols)]:
            label = f"{symbol} · {detail}"
            if len(label) > 72:
                label = label[:71] + "…"
            if st.button(
                label,
                key=f"{key_prefix}_{symbol}",
                use_container_width=True,
                help="Open holding evidence",
            ):
                set_holding_selection(symbol, nav_tickers=nav_tickers)


def _render_high_value_alerts(
    alerts: Sequence[DividendRiskAlert], *, include_holding_alerts: bool
) -> None:
    import streamlit as st

    from ui.design_system import render_status_badge

    concentration_codes = {ALERT_COMPANY_INCOME_CONCENTRATION, ALERT_SECTOR_INCOME_CONCENTRATION}
    high_alerts = [
        alert
        for alert in alerts
        if alert.severity == "high"
        and (include_holding_alerts or alert.code in concentration_codes)
    ]
    if not high_alerts:
        return

    st.markdown("**High portfolio alerts**")
    st.caption(
        "Educational flags only — not buy, sell, or hold advice. "
        "Concentration alerts need yield above 6%."
    )
    for alert in high_alerts:
        badge = "High concentration" if alert.code in concentration_codes else "High observed risk"
        cols = st.columns([1, 4])
        with cols[0]:
            render_status_badge(badge)
        with cols[1]:
            st.markdown(f"**{alert.title}**")
            st.caption(alert.message)


def portfolio_table_records(
    table_rows: Sequence[PortfolioClearRiskTableRow],
) -> list[dict[str, Any]]:
    return [
        {
            "Holding": row.symbol,
            "Company": row.company,
            "Est. annual income": row.estimated_annual_income,
            "Share of income %": row.income_share_pct,
            "Sustainability": row.sustainability_status,
            "Confidence": row.confidence,
            "Yield zone": row.yield_channel_zone,
            "FCF payout %": row.fcf_payout_pct,
            "Earnings payout %": row.earnings_payout_pct,
            "Yield %": row.dividend_yield_pct,
            "Debt/EBITDA": row.debt_to_ebitda,
            "Main signal": row.main_signal,
            "Data date": row.data_as_of,
            "Action": row.action,
        }
        for row in table_rows
    ]


def _render_concentration_summary(
    portfolio: PortfolioDividendIncomeRisk,
    *,
    zone_summary: str,
) -> None:
    import streamlit as st

    from services.clear_dividend_risk import CONCENTRATION_ALERT_MIN_YIELD_PCT
    from ui.design_system import render_status_badge

    company_detail = "—"
    if portfolio.largest_income_contributor is not None:
        symbol, _amount, share = portfolio.largest_income_contributor
        company_detail = f"{symbol} · {share:.0f}% of income"

    sector_detail = "—"
    if portfolio.largest_sector_income is not None:
        sector, _amount, share = portfolio.largest_sector_income
        sector_detail = f"{sector} · {share:.0f}% of income"

    cols = st.columns(3)
    with cols[0]:
        st.caption("Company concentration")
        render_status_badge(concentration_label(portfolio.company_concentration))
        st.caption(company_detail)
        st.caption(f"High alert if yield > {CONCENTRATION_ALERT_MIN_YIELD_PCT:.0f}%")
    with cols[1]:
        st.caption("Sector concentration")
        render_status_badge(concentration_label(portfolio.sector_concentration))
        st.caption(sector_detail)
        st.caption(f"High alert if yield > {CONCENTRATION_ALERT_MIN_YIELD_PCT:.0f}%")
    with cols[2]:
        st.caption("Yield-channel mix")
        st.caption(zone_summary if zone_summary != "—" else "Load yield charts for Weiss zones")
        st.caption("High yield vs history ≈ value unless coverage is stressed")


def _dividend_alert_table_markup(holdings: Sequence[HoldingDividendAlerts]) -> str:
    rows = []
    for rank, holding in enumerate(holdings, start=1):
        details = "".join(
            f"<li><strong>{escape(alert.title)}</strong> · {escape(alert.message)}</li>"
            for alert in holding.alerts
        )
        rows.append(
            f'<tr><td>{rank}</td><th scope="row">{escape(holding.symbol)}</th>'
            f"<td><ul>{details}</ul></td></tr>"
        )
    return (
        "<style>"
        ".ds-dividend-alert-table { width: 100%; border-collapse: collapse; }"
        ".ds-dividend-alert-table th, .ds-dividend-alert-table td {"
        " padding: 0.5rem; text-align: left; vertical-align: top;"
        " border-bottom: 1px solid var(--ds-border, #7d838b); }"
        ".ds-dividend-alert-table ul { margin: 0; padding-inline-start: 1.2rem;"
        " overflow-wrap: anywhere; }"
        "</style>"
        '<table class="ds-dividend-alert-table" aria-label="Ranked dividend alerts">'
        '<thead><tr><th scope="col">Rank</th><th scope="col">Ticker</th>'
        '<th scope="col">Alerts and evidence</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
    )


def _render_dividend_growers(growers: Sequence[DividendGrowthStreak]) -> None:
    import streamlit as st

    with st.expander("Dividend growers", expanded=bool(growers)):
        if not growers:
            st.caption("No current holdings meet the consecutive-raise criteria.")
            return
        st.caption(
            f"At least {MIN_DIVIDEND_GROWTH_YEARS} consecutive years with a regular dividend "
            "raise. Ranked by streak length, then annual payout growth. "
            "Payouts per share use the reported currency."
        )
        st.dataframe(
            [
                {
                    "Ticker": item.symbol,
                    "Years of raises": item.increase_years,
                    "1Y payout growth": item.year_over_year_pct,
                    "Streak CAGR": item.streak_cagr_pct,
                    "Annual payout/share": item.annual_dividend_per_share,
                    "Latest raise ex-date": item.last_raise_ex_date,
                }
                for item in growers
            ],
            width="stretch",
            hide_index=True,
            column_config={
                "1Y payout growth": st.column_config.NumberColumn(format="%.1f%%"),
                "Streak CAGR": st.column_config.NumberColumn(
                    format="%.1f%%", help="Compound annual payout growth over the verified streak."
                ),
                "Annual payout/share": st.column_config.NumberColumn(
                    format="%.4f", help="Total of the latest complete cycle by ex-date."
                ),
                "Latest raise ex-date": st.column_config.DateColumn(format="D MMM YYYY"),
            },
        )


def _render_grok_alert_scan() -> None:
    import streamlit as st

    from services.background_jobs import list_jobs
    from services.deferred_startup import JOB_PORTFOLIO_NEWS_ALERTS, schedule_portfolio_news_alerts

    jobs = [job for job in list_jobs() if job.kind == JOB_PORTFOLIO_NEWS_ALERTS]
    job = jobs[-1] if jobs else None
    running = job is not None and job.status in {"queued", "running"}

    @st.dialog("Confirm paid Grok AI scan")
    def _confirm_scan() -> None:
        st.warning("Cursor meters model usage by token and may charge the account tied to the key.")
        st.write(
            "This sends holding tickers, recent public headlines, and available financial "
            "and yield-channel summaries to Cursor for review by Grok."
        )
        confirm, cancel = st.columns(2)
        if confirm.button("Run paid scan", key="confirm_portfolio_news_scan", type="primary"):
            if schedule_portfolio_news_alerts():
                st.rerun()
            st.info("A news scan is already running or the portfolio is currently updating.")
        if cancel.button("Cancel", key="cancel_portfolio_news_scan"):
            st.rerun()

    st.caption("Cursor usage charges may apply.")
    if st.button(
        "Run Grok AI scan (paid)",
        key="scan_portfolio_news",
        help="Uses the Cursor API key saved in Admin.",
        disabled=running,
    ):
        _confirm_scan()
    if job is not None and running:
        st.progress(job.progress, text=job.message or "Checking headlines…")
    elif job is not None and job.status == "error":
        st.warning("Could not complete the scan. Check the Cursor configuration or try again.")


def _render_portfolio_alerts(
    nav_tickers: list[str],
    assessments: Mapping[str, HoldingDividendRiskAssessment],
    high_history_alerts: Sequence[HoldingDividendAlerts],
    *,
    price_alerts: Mapping[str, tuple[PriceDropAlert, ...]] | None = None,
    company_alerts: Mapping[str, CompanyRiskAlert] | None = None,
    allow_grok: bool,
) -> dict[str, str]:
    import streamlit as st

    from db.cursor_alert_credentials import cursor_alerts_configured
    from ui.portfolio_home import set_holding_selection

    st.subheader("Needs attention")
    if not nav_tickers:
        st.caption("No open holdings to check.")
        return {}

    symbols = set(nav_tickers)
    now = datetime.now(timezone.utc)
    grok_enabled = allow_grok and cursor_alerts_configured()
    report = st.session_state.get(PORTFOLIO_NEWS_SCAN_KEY) if grok_enabled else None
    reviewed: list[HoldingNewsAlert] = []
    if isinstance(report, PortfolioNewsScan):
        reviewed = [item for item in report.holdings if item.symbol in symbols]
    news_by_symbol = {item.symbol: item for item in reviewed if item.current_risk_event(now=now)}

    high_risk = {
        symbol: risk
        for symbol, risk in assessments.items()
        if symbol in symbols and risk.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    }
    payout_alerts = {
        holding.symbol: holding.alerts
        for holding in high_history_alerts
        if holding.symbol in symbols
    }
    price_by_symbol = {
        symbol: drops
        for symbol, drops in (price_alerts or {}).items()
        if symbol in symbols and drops
    }
    company_by_symbol = {
        symbol: alert for symbol, alert in (company_alerts or {}).items() if symbol in symbols
    }
    flagged = (
        high_risk.keys()
        | payout_alerts.keys()
        | news_by_symbol.keys()
        | price_by_symbol.keys()
        | company_by_symbol.keys()
    )
    critical = {
        symbol
        for symbol, item in news_by_symbol.items()
        if item.risk_event is not None and item.risk_event.is_critical
    }

    def priority(symbol: str) -> tuple[bool, int, str]:
        news = news_by_symbol.get(symbol)
        risk = assessments.get(symbol) if symbol in high_risk or symbol in payout_alerts else None
        published = news.cited_articles[0].published_at if news is not None else None
        if published is not None:
            evidence_date = published.date()
        elif risk is not None:
            evidence_date = risk.data_as_of
            if symbol in payout_alerts:
                evidence_date = risk.dividend_history_through or evidence_date
        else:
            evidence_date = None
        price = price_by_symbol.get(symbol)
        company = company_by_symbol.get(symbol)
        company_date = company.period_end if company is not None else None
        rank_date = max(
            evidence_date or date.min,
            price[0].as_of if price else date.min,
            company_date or date.min,
        )
        return (symbol not in critical, -rank_date.toordinal(), symbol)

    ordered_symbols = sorted(flagged, key=priority)
    priority_by_symbol = {
        symbol: "Critical" if symbol in critical else "High" for symbol in ordered_symbols
    }
    if ordered_symbols:
        st.caption(f"{len(critical)} Critical · {len(flagged) - len(critical)} High")
        preview_count = max(len(critical), 3)
        if len(ordered_symbols) > preview_count and not st.toggle(
            f"Show all {len(ordered_symbols)} alerts", key="home_show_all_priority_alerts"
        ):
            ordered_symbols = ordered_symbols[:preview_count]
    else:
        st.caption("No Critical or High alerts for individual holdings in the available data.")

    for symbol in ordered_symbols:
        news = news_by_symbol.get(symbol)
        event = news.risk_event if news is not None else None
        cuts = payout_alerts.get(symbol, ())
        drops = price_by_symbol.get(symbol, ())
        company = company_by_symbol.get(symbol)
        risk = high_risk.get(symbol)
        if event is not None:
            reason = event.value.capitalize()
        elif cuts:
            reason = cuts[0].title
        elif risk is not None and any(
            signal.code == SIGNAL_DIVIDEND_CUT_MAJOR and signal.severity == "high"
            for signal in risk.risk_signals
        ):
            reason = "Dividend cut"
        elif company is not None:
            reason = company.reasons[0]
        elif risk is not None and any(
            signal.code == SIGNAL_YIELD_TRAP for signal in risk.risk_signals
        ):
            reason = "Possible yield trap"
        elif drops:
            reason = f"Price down {drops[0].decline_pct:.1f}% over {drops[0].session_window}"
        else:
            reason = "Dividend sustainability risk"
        severity = priority_by_symbol[symbol]

        with st.expander(f"{severity} · {symbol} · {reason}"):
            if news is not None:
                _render_news_sources(news, now=now)

            if company is not None:
                _render_company_alert(company, primary_reason=reason)
            if cuts:
                st.caption("Market library · Dividend history")
                for alert in cuts:
                    st.text(alert.message)
            if risk is not None:
                signals = [
                    signal.message
                    for signal in risk.risk_signals
                    if signal.severity == "high"
                    and (not cuts or signal.code != SIGNAL_DIVIDEND_CUT_MAJOR)
                ]
                if signals:
                    period = (
                        f"Reporting period {format_as_of(risk.fundamentals_period_end)}"
                        if risk.fundamentals_period_end is not None
                        else "Reporting period unavailable"
                    )
                    st.caption(f"Market library · Dividend risk · {period}")
                    for message in signals[:3]:
                        st.text(message)
            if drops:
                st.caption(
                    f"Market library · Adjusted closes through {format_as_of(drops[0].as_of)}"
                )
                for drop in drops:
                    st.text(
                        f"Down {drop.decline_pct:.1f}% over {drop.session_window} "
                        f"from {format_as_of(drop.start_date)} "
                        f"(alert threshold {drop.threshold_pct:g}%)."
                    )
            if (assessment := assessments.get(symbol)) is not None:
                _render_yield_history(assessment)
            if st.button(f"Open {symbol} holding", key=f"news_alert_holding_{symbol}"):
                set_holding_selection(symbol, nav_tickers=nav_tickers)

    if grok_enabled:
        _render_grok_alert_scan()
        if isinstance(report, PortfolioNewsScan):
            if reviewed:
                completed = sum(item.reviewed or item.risk_event is not None for item in reviewed)
                st.caption(
                    f"Last Grok scan {report.checked_at:%b %d, %Y %H:%M} UTC "
                    f"· Articles reviewed for {completed} of {len(reviewed)} current holdings"
                )
            if report.provider_error:
                st.warning("Grok could not review every holding.")
    return priority_by_symbol


def _render_yield_history(assessment: HoldingDividendRiskAssessment) -> None:
    import streamlit as st

    for signal in assessment.risk_signals:
        if signal.code == SIGNAL_YIELD_CHANNEL_ZONE:
            st.caption(signal.message)
            break


def _render_news_sources(
    review: HoldingNewsAlert, *, now: datetime, include_recent: bool = False
) -> bool:
    import streamlit as st

    event = review.current_risk_event(now=now)
    sources = review.articles if include_recent else review.cited_articles
    articles = [article for article in sources if is_recent_news_article(article, now=now)]
    if not articles:
        return False
    if event is not None:
        sentiment = f" · {review.sentiment.title()} sentiment" if review.sentiment else ""
        st.caption(f"Grok news review · {event.value.capitalize()}{sentiment}")
        if review.summary:
            st.text(review.summary)
        if review.evidence_quote:
            st.text(review.evidence_quote)
    elif review.risk_event is not None:
        st.caption("The source for the previous alert is outside the current news window.")
    elif review.reviewed:
        st.caption("Grok found no priority event in the current reviewed articles.")
    else:
        st.caption("Recent articles · Grok review incomplete")

    cited = review.cited_articles if event is not None else ()
    # In the full stock view, lead with the sources that directly support the alert.
    articles.sort(key=lambda article: article not in cited)
    for index, article in enumerate(articles, start=1):
        source = f"{article.source} · {article.published_at:%d %b %Y}"
        if article in cited and include_recent:
            source += " · Alert source"
        st.caption(source)
        st.text(article.title)
        if article.url:
            st.link_button(f"Read {review.symbol} source {index}", article.url)
    return True


def render_holding_news_review(symbol: str) -> bool:
    """Reuse recent articles from the current portfolio scan in a holding's news tab."""
    import streamlit as st

    report = st.session_state.get(PORTFOLIO_NEWS_SCAN_KEY)
    if not isinstance(report, PortfolioNewsScan):
        return False
    review = next((item for item in report.holdings if item.symbol == symbol.upper()), None)
    if review is None:
        return False
    from db.cursor_alert_credentials import cursor_alerts_configured

    if not cursor_alerts_configured():
        return False
    return _render_news_sources(review, now=datetime.now(timezone.utc), include_recent=True)


def _render_company_alert(alert: CompanyRiskAlert, *, primary_reason: str | None = None) -> None:
    import streamlit as st

    period = (
        f"Reporting period {format_as_of(alert.period_end)}"
        if alert.period_end is not None
        else "Reporting period unavailable"
    )
    st.caption(f"Market library · Company fundamentals · {period}")
    for reason in alert.reasons:
        if reason != primary_reason:
            st.text(reason)
    for evidence in alert.evidence:
        st.text(evidence)


def render_portfolio_clear_dividend_risk(
    rows: Sequence[Any],
    *,
    table_key: str | None = None,
    vector_docs: Mapping[str, Any] | None = None,
    stock_by_symbol: Mapping[str, Any] | None = None,
    yield_channels: Mapping[str, Any] | None = None,
    compact: bool = False,
    priority_container: DeltaGenerator | None = None,
) -> PortfolioClearRiskView | None:
    """Render the risk evidence and, on Home, place priority alerts at the top."""
    from collections import Counter

    import pandas as pd
    import streamlit as st

    from services.portfolio_open_holdings import open_portfolio_symbols
    from services.portfolio_session import is_demo_session
    from ui.design_system import (
        render_disclaimer_banner,
        render_home_panel,
        render_html,
        render_section_header,
    )
    from ui.session_keys import HOME_CLEAR_DIVIDEND_RISK_TABLE_KEY

    if table_key is None:
        table_key = HOME_CLEAR_DIVIDEND_RISK_TABLE_KEY

    if not rows:
        return None

    if vector_docs is None:
        cached_docs = st.session_state.get("portfolio_vector_docs") or {}
        vector_docs = cached_docs if isinstance(cached_docs, dict) else {}
    if stock_by_symbol is None:
        cached_stocks = st.session_state.get("portfolio_stock_cache") or {}
        stock_by_symbol = cached_stocks if isinstance(cached_stocks, dict) else {}
    if yield_channels is None:
        cached_channels = st.session_state.get("portfolio_yield_cache") or {}
        yield_channels = cached_channels if isinstance(cached_channels, dict) else {}

    demo = is_demo_session()
    view = build_portfolio_clear_dividend_risk(
        rows,
        vector_docs=vector_docs,
        stock_by_symbol=stock_by_symbol,
        yield_channels=yield_channels,
        open_symbols=None if demo else open_portfolio_symbols(),
    )
    portfolio = view.portfolio
    nav_tickers = [row.symbol for row in view.table_rows]
    high_history_alerts = tuple(
        HoldingDividendAlerts(holding.symbol, high_alerts)
        for holding in view.history_alerts
        if (high_alerts := tuple(alert for alert in holding.alerts if alert.severity == "high"))
    )

    if compact:
        with priority_container if priority_container is not None else nullcontext():
            priorities = _render_portfolio_alerts(
                nav_tickers,
                view.assessments,
                high_history_alerts,
                price_alerts=view.price_alerts,
                company_alerts=view.company_alerts,
                allow_grok=not demo,
            )
            _render_high_value_alerts(view.alerts, include_holding_alerts=False)
            if (
                not demo
                and not yield_channels
                and not st.session_state.get("portfolio_analysis_ready")
                and any((getattr(row, "annual_income", None) or 0) > 0 for row in rows)
            ):
                from services.deferred_startup import trigger_yield_preload

                st.button(
                    "Load yield history",
                    key="home_load_risk_yield_history",
                    help="Build yield channels from saved market data in the background.",
                    on_click=trigger_yield_preload,
                    kwargs={"allow_library_backfill": False},
                )
        view = replace(view, priority_by_symbol=priorities)
    else:
        with st.expander("High dividend history alerts", expanded=bool(high_history_alerts)):
            if high_history_alerts:
                st.caption("Largest regular payout reductions first.")
                render_html(_dividend_alert_table_markup(high_history_alerts))
            else:
                st.caption("No high alerts in the available dividend history.")

    _render_dividend_growers(view.dividend_growers)

    render_home_panel(
        "Dividend income risk",
        "Review payout coverage, dividend cuts, and sustained shifts in trailing yield. "
        f"Research only · methodology {METHODOLOGY_VERSION}.",
        portfolio_income_metric_items(portfolio)[1:3]
        if compact
        else portfolio_income_metric_items(portfolio),
    )

    watch_items = _watch_chip_items(view.table_rows)
    with st.expander("Holdings to watch", expanded=False) if compact else nullcontext():
        render_html('<div class="ds-watch-panel">')
        render_section_header(
            "Holdings to watch",
            "Monitor and High observed risk — click a holding to open evidence.",
        )
        render_html(
            '<div class="ds-watch-legend">'
            '<span><i class="ds-watch-dot ds-watch-dot-risky"></i> High</span>'
            '<span><i class="ds-watch-dot ds-watch-dot-watch"></i> Monitor</span>'
            '<span><i class="ds-watch-dot ds-watch-dot-healthy"></i> Lower risk stays off this list</span>'
            "</div>"
        )
        if watch_items:
            _render_watch_holding_buttons(watch_items, nav_tickers=nav_tickers)
        else:
            st.caption(
                "Nothing on Monitor or High right now — coverage looks calm across holdings."
            )
        render_html("</div>")

    zone_counts = Counter(
        row.yield_channel_zone
        for row in view.table_rows
        if row.yield_channel_zone and row.yield_channel_zone != "—"
    )
    zone_summary = (
        " · ".join(f"{zone} {count}" for zone, count in zone_counts.most_common())
        if zone_counts
        else "—"
    )
    _render_concentration_summary(portfolio, zone_summary=zone_summary)
    if not compact:
        _render_high_value_alerts(view.alerts, include_holding_alerts=True)

    if not view.table_rows:
        st.info("No open holdings with dividend-risk assessments yet.")
        render_disclaimer_banner(DISCLAIMER)
        return view

    with st.expander(
        "All holdings · income & evidence", expanded=bool(watch_items) and not compact
    ):
        st.caption("Select a row to open holding evidence. Sorted by risk severity.")
        frame = pd.DataFrame(portfolio_table_records(view.table_rows))
        selection = st.dataframe(
            frame,
            use_container_width=True,
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=table_key,
            column_config={
                "Holding": st.column_config.TextColumn(width="small"),
                "Company": st.column_config.TextColumn(width="medium"),
                "Est. annual income": st.column_config.NumberColumn(
                    "Est. annual gross USD", format="$%.2f"
                ),
                "Share of income %": st.column_config.NumberColumn(
                    "Share of est. income %", format="%.1f%%"
                ),
                "Sustainability": st.column_config.TextColumn(width="medium"),
                "Confidence": st.column_config.TextColumn(width="small"),
                "Yield zone": st.column_config.TextColumn(width="small"),
                "FCF payout %": st.column_config.NumberColumn(format="%.1f%%"),
                "Earnings payout %": st.column_config.NumberColumn(format="%.1f%%"),
                "Yield %": st.column_config.NumberColumn(format="%.1f%%"),
                "Debt/EBITDA": st.column_config.NumberColumn(format="%.1fx"),
                "Main signal": st.column_config.TextColumn(width="large"),
                "Data date": st.column_config.TextColumn(width="medium"),
                "Action": st.column_config.TextColumn(width="small"),
            },
        )

        selected_rows = getattr(getattr(selection, "selection", None), "rows", None) or []
        if selected_rows:
            index = int(selected_rows[0])
            if 0 <= index < len(view.table_rows):
                from ui.portfolio_home import set_holding_selection

                set_holding_selection(
                    view.table_rows[index].symbol,
                    nav_tickers=nav_tickers,
                )

    render_disclaimer_banner(DISCLAIMER)
    return view


# Re-export enums for tests / callers that only import the panel module.
__all__ = [
    "DISCLAIMER",
    "ConcentrationLevel",
    "ConfidenceLevel",
    "DividendRiskAlert",
    "HoldingDividendRiskAssessment",
    "METHODOLOGY_VERSION",
    "PortfolioClearRiskTableRow",
    "PortfolioClearRiskView",
    "RiskLevel",
    "RiskSignal",
    "assess_holding_for_ui",
    "build_portfolio_clear_dividend_risk",
    "concentration_label",
    "confidence_label",
    "elevated_holdings_for_display",
    "evidence_table_rows",
    "format_as_of",
    "format_income",
    "portfolio_income_metric_items",
    "portfolio_table_records",
    "primary_signal_messages",
    "render_holding_clear_dividend_risk",
    "render_portfolio_clear_dividend_risk",
    "resolve_estimated_annual_income",
]
