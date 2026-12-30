"""Tests for Clear Dividend Risk holding evidence UI helpers (PR 2)."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from services.clear_dividend_risk import (
    METHODOLOGY_VERSION,
    ConfidenceLevel,
    DividendRiskEvidence,
    RiskLevel,
    SecurityType,
    assess_holding_dividend_risk,
)
from ui.clear_dividend_risk_panel import (
    DISCLAIMER,
    assess_holding_for_ui,
    confidence_label,
    elevated_holdings_for_display,
    evidence_table_rows,
    format_as_of,
    format_income,
    primary_signal_messages,
    resolve_estimated_annual_income,
)
from ui.design_system import _health_panel_markup, status_class_for_label


def test_status_labels_map_to_design_tokens() -> None:
    assert status_class_for_label("Lower observed risk") == "healthy"
    assert status_class_for_label("Monitor") == "watch"
    assert status_class_for_label("High observed risk") == "risky"
    assert status_class_for_label("Insufficient data") == "unknown"
    assert status_class_for_label("Special analysis required") == "unknown"
    assert status_class_for_label("High") == "confirmed"
    assert status_class_for_label("Medium") == "watch"
    assert status_class_for_label("Low") == "unknown"
    assert status_class_for_label("None") == "healthy"
    assert status_class_for_label("Diversified") == "healthy"
    assert status_class_for_label("Monitor concentration") == "watch"
    assert status_class_for_label("High concentration") == "risky"


def test_health_panel_title_uses_sustainability() -> None:
    markup = _health_panel_markup(
        "Monitor",
        ("FCF payout is 88%.",),
        title="Dividend sustainability",
    )
    assert "Dividend sustainability · Monitor" in markup
    assert "FCF payout is 88%." in markup


def test_assess_holding_for_ui_prefers_document_evidence(monkeypatch) -> None:
    import sys
    from unittest.mock import MagicMock

    mock_st = MagicMock()
    mock_st.session_state = {}
    monkeypatch.setitem(sys.modules, "streamlit", mock_st)

    doc = SimpleNamespace(
        symbol="KO",
        name="Coca-Cola",
        sector="Consumer Staples",
        industry="Beverages",
        annual_dividend=1.84,
        payout_ratio=55.0,
        fcf_payout_ratio=60.0,
        dividend_coverage=1.8,
        dividend_cagr_5y=4.0,
        dividend_history=[],
        last_updated=date(2026, 6, 30),
        source=SimpleNamespace(value="yahoo"),
    )
    result = assess_holding_for_ui(symbol="KO", vector_doc=doc, today=date(2026, 8, 6))
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK
    assert result.methodology_version == METHODOLOGY_VERSION
    assert result.data_as_of == date(2026, 6, 30)


def test_primary_signals_and_evidence_rows() -> None:
    assessment = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="X",
            security_type=SecurityType.STANDARD,
            annual_dividend=1.0,
            fcf_payout_ratio=120.0,
            earnings_payout_ratio=55.0,
            dividend_coverage=1.5,
            data_as_of=date(2026, 6, 30),
            source_names=("yahoo",),
        ),
        today=date(2026, 8, 6),
    )
    messages = primary_signal_messages(assessment)
    assert messages
    assert "120" in messages[0]
    rows = evidence_table_rows(assessment)
    labels = [label for label, _ in rows]
    assert "Dividend sustainability" in labels
    assert "Methodology" in labels
    assert any(label == "Signal · Monitor" and "120.0%" in detail for label, detail in rows)
    assert DISCLAIMER
    assert "not financial advice" in DISCLAIMER.lower()
    assert "does not recommend buying, selling, or holding" in DISCLAIMER.lower()


def test_dividend_alerts_group_all_alerts_and_rank_by_impact() -> None:
    from ui.clear_dividend_risk_panel import build_portfolio_clear_dividend_risk

    dates = [date(2025, 8, 1), date(2025, 11, 1), *(date(2026, m, 1) for m in (2, 5, 8))]
    amounts = {
        "ZCUT": [1.0, 0.75, 0.75, 0.75, 0.75],
        "ACUT": [1.0, 0.9, 0.9, 0.9, 0.9],
        "OVERDUE": [1.0, 1.0],
        "FROZEN": [1.0] * 5,
        "SOLD": [1.0, 0.75, 0.75, 0.75, 0.75],
    }
    docs = {
        symbol: SimpleNamespace(
            symbol=symbol,
            dividend_history=[
                SimpleNamespace(ex_date=day, amount=amount)
                for day, amount in zip(dates, rates, strict=False)
            ],
        )
        for symbol, rates in amounts.items()
    }
    docs["SLOWING"] = SimpleNamespace(
        symbol="SLOWING",
        dividend_history=[
            SimpleNamespace(ex_date=date(year, month, 1), amount=amount)
            for year, amount in [(2023, 1.00), (2024, 1.20), (2025, 1.26), (2026, 1.30)]
            for month in (2, 5, 8, 11)
        ],
    )
    view = build_portfolio_clear_dividend_risk(
        [SimpleNamespace(ticker=symbol, shares=5) for symbol in (*docs, "  zcut ")],
        vector_docs=docs,
        open_symbols=set(docs) - {"SOLD"},
        today=date(2026, 8, 6),
    )
    assert [(row.symbol, [alert.title for alert in row.alerts]) for row in view.history_alerts] == [
        ("ZCUT", ["Dividend cut", "No dividend increase in 12 months"]),
        ("ACUT", ["Dividend cut", "No dividend increase in 12 months"]),
        ("OVERDUE", ["Dividend update overdue"]),
        ("FROZEN", ["No dividend increase in 12 months"]),
        ("SLOWING", ["Dividend growth slowed"]),
    ]
    assert {row.symbol for row in view.table_rows} == set(docs) - {"SOLD"}


def test_render_dividend_alerts_checks_live_holdings_even_with_stale_rows(
    tmp_path, monkeypatch
) -> None:
    from streamlit.testing.v1 import AppTest

    from services.portfolio_context import create_portfolio_context
    from services.portfolio_open_holdings import open_portfolio_symbols

    ctx = create_portfolio_context(tmp_path / "portfolio.db")
    for symbol in ("OPEN", "SOLD", "GROW", "GROWFAST", "SOLDGROW", "NOPAYOUT"):
        ctx.portfolio.upsert_holding(symbol, shares=5.0, avg_cost_per_share=50.0)
    ctx.portfolio.drop_holding("SOLD")
    ctx.portfolio.drop_holding("SOLDGROW")
    monkeypatch.setattr(
        "services.portfolio_open_holdings.open_portfolio_symbols",
        lambda: open_portfolio_symbols(db_path=ctx.db_path),
    )

    app = AppTest.from_string(
        """
from datetime import date, timedelta
from types import SimpleNamespace

import streamlit as st

from ui.clear_dividend_risk_panel import render_portfolio_clear_dividend_risk

history = [
    SimpleNamespace(ex_date=date.today() - timedelta(days=days), amount=amount)
    for days, amount in ((370, 1.0), (279, 0.75), (188, 0.75), (97, 0.75), (6, 0.75))
]
amounts = {
    "GROW": (1.0, 1.05, 1.11),
    "GROWFAST": (1.0, 1.10, 1.25),
    "SOLDGROW": (1.0, 1.12, 1.30),
}
histories = {"OPEN": history, "SOLD": history, "NOPAYOUT": []}
for symbol, rates in amounts.items():
    histories[symbol] = [
        SimpleNamespace(
            ex_date=date.today() - timedelta(days=30 + 91 * (11 - index)), amount=amount
        )
        for index, amount in enumerate([rate for rate in rates for _ in range(4)])
    ]
rows = [SimpleNamespace(ticker=symbol, shares=5) for symbol in histories]
docs = {
    symbol: SimpleNamespace(symbol=symbol, dividend_history=payments)
    for symbol, payments in histories.items()
}
render_portfolio_clear_dividend_risk(
    rows, vector_docs=docs, stock_by_symbol={}, yield_channels={},
    compact=st.session_state.get("compact", False),
)
"""
    ).run()
    assert not app.exception
    markup = next(node.value for node in app.get("html") if "Ranked dividend alerts" in node.value)
    assert markup.count('scope="row"') == 1
    assert '<td>1</td><th scope="row">OPEN</th>' in markup
    assert "SOLD" not in markup
    assert "<strong>Dividend cut</strong>" in markup
    assert "No dividend increase in 12 months" not in markup

    growers = next(item for item in app.expander if item.label == "Dividend growers")
    assert growers.proto.expanded
    records = next(frame.value for frame in app.dataframe if "Years of raises" in frame.value)
    assert records["Ticker"].tolist() == ["GROWFAST", "GROW"]
    assert records["Years of raises"].tolist() == [2, 2]

    app.session_state["compact"] = True
    app.run()
    assert not app.exception
    assert [item.label for item in app.expander if item.label.startswith("High · ")] == [
        "High · OPEN · Dividend cut"
    ]


def test_build_portfolio_clear_dividend_risk_summary() -> None:
    from types import SimpleNamespace

    from ui.clear_dividend_risk_panel import (
        build_portfolio_clear_dividend_risk,
        concentration_label,
        portfolio_income_metric_items,
        portfolio_table_records,
    )

    rows = [
        SimpleNamespace(
            ticker="KO",
            company="Coca-Cola",
            shares=10.0,
            annual_income=400.0,
            sector="Consumer Staples",
        ),
        SimpleNamespace(
            ticker="HI",
            company="High Risk Co",
            shares=5.0,
            annual_income=600.0,
            sector="Energy",
        ),
    ]
    docs = {
        "KO": SimpleNamespace(
            symbol="KO",
            name="Coca-Cola",
            sector="Consumer Staples",
            industry="Beverages",
            annual_dividend=1.84,
            payout_ratio=55.0,
            fcf_payout_ratio=60.0,
            dividend_coverage=1.8,
            dividend_cagr_5y=4.0,
            dividend_history=[],
            last_updated=date(2026, 6, 30),
            source=SimpleNamespace(value="yahoo"),
        ),
        "HI": SimpleNamespace(
            symbol="HI",
            name="High Risk Co",
            sector="Energy",
            industry="Oil",
            annual_dividend=2.0,
            dividend_yield=7.5,
            payout_ratio=125.0,
            fcf_payout_ratio=130.0,
            dividend_coverage=0.8,
            dividend_cagr_5y=1.0,
            dividend_history=[],
            last_updated=date(2026, 6, 30),
            source=SimpleNamespace(value="yahoo"),
        ),
    }
    view = build_portfolio_clear_dividend_risk(
        rows,
        vector_docs=docs,
        today=date(2026, 8, 6),
    )
    portfolio = view.portfolio
    assert portfolio.total_estimated_annual_income == 1000.0
    assert portfolio.income_elevated_risk == 600.0
    assert portfolio.income_by_risk_level[RiskLevel.HIGH_OBSERVED_RISK.value] == 600.0
    assert portfolio.income_by_risk_level[RiskLevel.LOWER_OBSERVED_RISK.value] == 400.0
    assert portfolio.high_risk_holdings_count == 1
    assert portfolio.elevated_holdings_count == 1
    assert portfolio.income_elevated_share_pct == 60.0
    assert portfolio.company_concentration.value in {"MONITOR", "HIGH"}
    assert portfolio.largest_income_contributor is not None
    assert portfolio.largest_income_contributor[0] == "HI"
    assert view.table_rows[0].symbol == "HI"
    assert view.table_rows[0].action == "Review evidence"
    assert view.table_rows[0].sustainability_status == "High observed risk"
    assert view.table_rows[0].fcf_payout_pct == 130.0
    assert view.alerts  # high FCF payout + concentration from HI at 60%

    metrics = portfolio_income_metric_items(portfolio)
    labels = [item[0] for item in metrics]
    assert "Est. annual dividends" in labels
    assert "Est. annual dividends to review" in labels
    assert "Holdings to watch" in labels
    assert "risk-adjusted" not in " ".join(labels).lower()
    watch = elevated_holdings_for_display(view.table_rows)
    assert watch
    assert watch[0].symbol == "HI"

    records = portfolio_table_records(view.table_rows)
    assert records[0]["Action"] == "Review evidence"
    assert "Sustainability" in records[0]
    assert "FCF payout %" in records[0]
    assert "Yield zone" in records[0]
    assert concentration_label(portfolio.company_concentration)


def test_build_portfolio_applies_yield_channel_zone() -> None:
    """Weiss yield-channel cache should surface as Yield zone on the Home table."""
    from types import SimpleNamespace

    from ui.clear_dividend_risk_panel import build_portfolio_clear_dividend_risk

    rows = [
        SimpleNamespace(
            ticker="KO",
            company="Coca-Cola",
            shares=10.0,
            annual_income=400.0,
            sector="Consumer Staples",
        ),
    ]
    docs = {
        "KO": SimpleNamespace(
            symbol="KO",
            name="Coca-Cola",
            sector="Consumer Staples",
            industry="Beverages",
            annual_dividend=1.84,
            payout_ratio=55.0,
            fcf_payout_ratio=60.0,
            dividend_coverage=1.8,
            dividend_cagr_5y=4.0,
            dividend_history=[],
            last_updated=date(2026, 6, 30),
            source=SimpleNamespace(value="yahoo"),
        ),
    }
    channels = {
        "KO": SimpleNamespace(
            zone="Deep Value",
            percentile=92.0,
            current_yield=5.4,
            median_yield=3.1,
        ),
    }
    view = build_portfolio_clear_dividend_risk(
        rows,
        vector_docs=docs,
        yield_channels=channels,
        today=date(2026, 8, 6),
    )
    assert view.table_rows[0].yield_channel_zone == "Deep Value"
    assert view.table_rows[0].sustainability_status == "Lower observed risk"


def test_format_helpers_and_income_resolution() -> None:
    assert format_as_of(date(2026, 6, 30)) == "June 30, 2026"
    assert format_as_of(None) == "Not available"
    assert format_income(240.0) == "$240.00"
    assert format_income(None) == "Not available"
    assert confidence_label(ConfidenceLevel.MEDIUM) == "Medium"

    rows = [SimpleNamespace(ticker="KO", annual_income=240.0)]
    assert resolve_estimated_annual_income("ko", portfolio_rows=rows) == 240.0
    assert resolve_estimated_annual_income("KO", estimated_annual_income=99.0) == 99.0
    assert resolve_estimated_annual_income("MSFT", portfolio_rows=rows) is None
