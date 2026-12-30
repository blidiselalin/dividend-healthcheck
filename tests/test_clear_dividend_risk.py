"""Unit tests for Clear Dividend Risk assessment (PR 1 — service only)."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from services.clear_dividend_risk import (
    ALERT_COMPANY_INCOME_CONCENTRATION,
    ALERT_DIVIDEND_CUT_MAJOR,
    ALERT_FCF_NEGATIVE,
    ALERT_MATERIAL_INSUFFICIENT_DATA,
    ALERT_MATERIAL_STALE_EVIDENCE,
    ALERT_SECTOR_INCOME_CONCENTRATION,
    METHODOLOGY_VERSION,
    SIGNAL_CONFLICTING_COVERAGE,
    SIGNAL_DATA_FRESHNESS_WARNING,
    SIGNAL_DATA_STALE,
    SIGNAL_DIVIDEND_CAGR_NEGATIVE,
    SIGNAL_DIVIDEND_CUT_MAJOR,
    SIGNAL_DIVIDEND_CUT_MINOR,
    SIGNAL_EARNINGS_NEGATIVE,
    SIGNAL_EARNINGS_PAYOUT_CRITICAL,
    SIGNAL_FCF_NEGATIVE,
    SIGNAL_FCF_PAYOUT_CRITICAL,
    SIGNAL_FCF_PAYOUT_ELEVATED,
    SIGNAL_MISSING_AS_OF,
    SIGNAL_MISSING_CORE,
    SIGNAL_MULTI_MONITOR,
    SIGNAL_REIT_MISSING_AFFO_FFO,
    SIGNAL_UNSUPPORTED_TYPE,
    SIGNAL_YIELD_CHANNEL_ZONE,
    SIGNAL_YIELD_TRAP,
    SIGNAL_ZERO_DENOMINATOR,
    ConcentrationLevel,
    ConfidenceLevel,
    DividendPaymentEvidence,
    DividendRiskEvidence,
    PortfolioHoldingIncomeInput,
    RiskLevel,
    SecurityType,
    assess_holding_dividend_risk,
    assess_holdings_dividend_risk,
    assess_portfolio_dividend_income_risk,
    build_high_value_dividend_risk_alerts,
    dividend_growth_streak,
    dividend_history_alerts,
    infer_security_type,
    with_yield_channel,
)

TODAY = date(2026, 8, 6)


def _pay(
    year: int, month: int, day: int, amount: float, frequency: str = "quarterly"
) -> DividendPaymentEvidence:
    return DividendPaymentEvidence(
        ex_date=date(year, month, day), amount=amount, frequency=frequency
    )


def _healthy(**overrides) -> DividendRiskEvidence:
    base = {
        "symbol": "KO",
        "security_type": SecurityType.STANDARD,
        "sector": "Consumer Staples",
        "industry": "Beverages",
        "annual_dividend": 1.84,
        "earnings_payout_ratio": 55.0,
        "fcf_payout_ratio": 60.0,
        "dividend_coverage": 1.8,
        "dividend_cagr_3y": 4.0,
        "dividend_payments": (
            _pay(2024, 3, 1, 0.46),
            _pay(2024, 6, 1, 0.46),
            _pay(2024, 9, 1, 0.46),
            _pay(2024, 12, 1, 0.46),
            _pay(2025, 3, 1, 0.48),
            _pay(2025, 6, 1, 0.48),
            _pay(2025, 9, 1, 0.48),
            _pay(2025, 12, 1, 0.48),
        ),
        "data_as_of": date(2026, 6, 30),
        "source_names": ("yahoo",),
    }
    base.update(overrides)
    return DividendRiskEvidence(**base)


def _codes(result) -> set[str]:
    return {s.code for s in result.risk_signals}


def test_healthy_coverage_lower_observed_risk() -> None:
    result = assess_holding_dividend_risk(_healthy(), today=TODAY)
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK
    assert result.confidence is ConfidenceLevel.HIGH
    assert result.methodology_version == METHODOLOGY_VERSION
    assert result.data_as_of == date(2026, 6, 30)
    assert "yahoo" in result.source_names
    assert result.observed_values["fcf_payout_ratio"] == 60.0


def test_fcf_payout_80_to_100_monitor() -> None:
    result = assess_holding_dividend_risk(_healthy(fcf_payout_ratio=88.0), today=TODAY)
    assert result.risk_level is RiskLevel.MONITOR
    assert SIGNAL_FCF_PAYOUT_ELEVATED in _codes(result)
    assert result.observed_values["fcf_payout_ratio"] == 88.0


def test_single_fcf_payout_above_100_stays_on_monitor() -> None:
    result = assess_holding_dividend_risk(_healthy(fcf_payout_ratio=120.0), today=TODAY)
    assert result.risk_level is RiskLevel.MONITOR
    assert (
        next(
            signal.severity
            for signal in result.risk_signals
            if signal.code == SIGNAL_FCF_PAYOUT_CRITICAL
        )
        == "monitor"
    )


def test_fcf_payout_high_when_earnings_coverage_confirms_shortfall() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=120.0, earnings_payout_ratio=None, dividend_coverage=0.8),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    high = {signal.code for signal in result.risk_signals if signal.severity == "high"}
    assert {SIGNAL_FCF_PAYOUT_CRITICAL, SIGNAL_EARNINGS_PAYOUT_CRITICAL} <= high


def test_fcf_payout_high_with_debt_and_interest_pressure() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=125.0, debt_to_ebitda=9.0, interest_coverage=0.8),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert any(
        "Debt/EBITDA at 9.0x and interest coverage at 0.8x" in signal.message
        for signal in result.risk_signals
        if signal.severity == "high"
    )


def test_conflicting_earnings_metrics_cannot_confirm_the_fcf_shortfall() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=120.0, earnings_payout_ratio=125.0, dividend_coverage=1.2),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.MONITOR
    assert any(
        "disagree on whether earnings cover the dividend" in s.message for s in result.risk_signals
    )


def test_soft_leverage_and_yield_do_not_auto_high() -> None:
    result = assess_holding_dividend_risk(
        _healthy(dividend_yield=15.0, debt_to_ebitda=9.0, interest_coverage=0.5),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.MONITOR
    assert result.risk_level is not RiskLevel.HIGH_OBSERVED_RISK


def test_hard_multi_monitor_escalates_to_high() -> None:
    payments = (
        _pay(2024, 3, 1, 1.00),
        _pay(2024, 6, 1, 1.00),
        _pay(2024, 9, 1, 1.00),
        _pay(2024, 12, 1, 1.00),
        _pay(2025, 3, 1, 0.95),
        _pay(2025, 6, 1, 0.95),
        _pay(2025, 9, 1, 0.95),
        _pay(2025, 12, 1, 0.95),
    )
    result = assess_holding_dividend_risk(
        _healthy(
            fcf_payout_ratio=88.0,
            earnings_payout_ratio=85.0,
            dividend_payments=payments,
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert SIGNAL_MULTI_MONITOR in _codes(result)


def _yield_channel(
    *,
    days_old: int = 1,
    high_sessions: int = 12,
    sample_count: int = 272,
    trailing_dividend: float = 1.84,
) -> SimpleNamespace:
    dates = [
        day
        for offset in range(days_old + 400, days_old - 1, -1)
        if (day := TODAY - timedelta(days=offset)).weekday() < 5
    ][-sample_count:]
    return SimpleNamespace(
        zone="Deep Value",
        percentile=95.0,
        current_yield=6.2,
        current_dividend=trailing_dividend,
        median_yield=3.2,
        yield_90th=5.2,
        dates=dates,
        yields=[3.2] * (len(dates) - high_sessions) + [6.2] * high_sessions,
    )


def test_yield_channel_deep_value_healthy_is_not_high() -> None:
    evidence = with_yield_channel(_healthy(dividend_yield=5.5), _yield_channel())
    result = assess_holding_dividend_risk(evidence, today=TODAY)
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK
    assert SIGNAL_YIELD_CHANNEL_ZONE in _codes(result)
    assert SIGNAL_YIELD_TRAP not in _codes(result)
    assert result.observed_values["dividend_yield"] == 5.5
    assert result.observed_values["yield_channel_high_sessions"] == 12


def test_high_yield_does_not_promote_a_single_fcf_payout_estimate() -> None:
    evidence = with_yield_channel(
        _healthy(
            fcf_payout_ratio=110.0,
            fundamentals_period_end=date(2026, 6, 30),
        ),
        _yield_channel(),
    )
    result = assess_holding_dividend_risk(evidence, today=TODAY)
    assert result.risk_level is RiskLevel.MONITOR
    assert SIGNAL_YIELD_TRAP not in _codes(result)


def test_yield_trap_deep_value_plus_confirmed_coverage_stress() -> None:
    evidence = with_yield_channel(
        _healthy(
            fcf_payout_ratio=110.0,
            earnings_payout_ratio=125.0,
            dividend_coverage=0.8,
        ),
        _yield_channel(),
    )
    result = assess_holding_dividend_risk(evidence, today=TODAY)
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert SIGNAL_YIELD_TRAP in _codes(result)


@pytest.mark.parametrize(
    ("channel_changes", "report_date", "level"),
    [
        ({}, date(2026, 6, 30), RiskLevel.HIGH_OBSERVED_RISK),
        ({"days_old": 8}, date(2026, 6, 30), RiskLevel.MONITOR),
        ({"high_sessions": 1}, date(2026, 6, 30), RiskLevel.MONITOR),
        ({"sample_count": 100}, date(2026, 6, 30), RiskLevel.MONITOR),
        ({"trailing_dividend": 2.65}, date(2026, 6, 30), RiskLevel.MONITOR),
        ({}, date(2026, 3, 31), RiskLevel.MONITOR),
        ({}, None, RiskLevel.MONITOR),
    ],
)
def test_yield_trap_requires_sustained_recent_history_and_dated_payout_pressure(
    channel_changes, report_date, level
) -> None:
    evidence = with_yield_channel(
        _healthy(
            fcf_payout_ratio=92.0,
            earnings_payout_ratio=86.0,
            dividend_coverage=1.16,
            fundamentals_period_end=report_date,
        ),
        _yield_channel(**channel_changes),
    )
    result = assess_holding_dividend_risk(evidence, today=TODAY)
    assert result.risk_level is level
    assert (SIGNAL_YIELD_TRAP in _codes(result)) == (level is RiskLevel.HIGH_OBSERVED_RISK)


def test_negative_fcf_while_paying_requires_corroboration() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=-10.0, fcf_periods=(-5.0, 2.0)),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.MONITOR
    assert SIGNAL_FCF_NEGATIVE in _codes(result)
    repeated = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=-10.0, fcf_periods=(-5.0, -2.0)),
        today=TODAY,
    )
    assert repeated.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert "two consecutive comparable periods" in repeated.summary


def test_negative_eps_while_paying() -> None:
    result = assess_holding_dividend_risk(
        _healthy(
            fcf_payout_ratio=None,
            earnings_payout_ratio=None,
            dividend_coverage=-0.2,
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert SIGNAL_EARNINGS_NEGATIVE in _codes(result)


def test_recent_regular_dividend_cut_major() -> None:
    payments = (
        _pay(2024, 3, 1, 1.00),
        _pay(2024, 6, 1, 1.00),
        _pay(2024, 9, 1, 1.00),
        _pay(2024, 12, 1, 1.00),
        _pay(2025, 3, 1, 0.80),
        _pay(2025, 6, 1, 0.80),
        _pay(2025, 9, 1, 0.80),
        _pay(2025, 12, 1, 0.80),
    )
    result = assess_holding_dividend_risk(_healthy(dividend_payments=payments), today=TODAY)
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert SIGNAL_DIVIDEND_CUT_MAJOR in _codes(result)


def test_regular_dividend_cut_minor_monitor() -> None:
    payments = (
        _pay(2024, 3, 1, 1.00),
        _pay(2024, 6, 1, 1.00),
        _pay(2024, 9, 1, 1.00),
        _pay(2024, 12, 1, 1.00),
        _pay(2025, 3, 1, 0.95),
        _pay(2025, 6, 1, 0.95),
        _pay(2025, 9, 1, 0.95),
        _pay(2025, 12, 1, 0.95),
    )
    result = assess_holding_dividend_risk(_healthy(dividend_payments=payments), today=TODAY)
    assert result.risk_level is RiskLevel.MONITOR
    assert SIGNAL_DIVIDEND_CUT_MINOR in _codes(result)


def test_special_dividend_removed_from_cut_detection() -> None:
    payments = (
        _pay(2024, 3, 1, 0.50),
        _pay(2024, 6, 1, 0.50),
        _pay(2024, 9, 1, 0.50),
        _pay(2024, 12, 1, 0.50),
        _pay(2024, 12, 15, 5.00, frequency="special"),
        _pay(2025, 3, 1, 0.52),
        _pay(2025, 6, 1, 0.52),
        _pay(2025, 9, 1, 0.52),
        _pay(2025, 12, 1, 0.52),
    )
    result = assess_holding_dividend_risk(_healthy(dividend_payments=payments), today=TODAY)
    assert SIGNAL_DIVIDEND_CUT_MAJOR not in _codes(result)
    assert SIGNAL_DIVIDEND_CUT_MINOR not in _codes(result)
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK


def test_stock_split_adjustment_not_treated_as_cut() -> None:
    payments = (
        _pay(2024, 3, 1, 2.00),
        _pay(2024, 6, 1, 2.00),
        _pay(2024, 9, 1, 2.00),
        _pay(2024, 12, 1, 2.00),
        _pay(2025, 3, 1, 1.00),
        _pay(2025, 6, 1, 1.00),
        _pay(2025, 9, 1, 1.00),
        _pay(2025, 12, 1, 1.00),
    )
    result = assess_holding_dividend_risk(_healthy(dividend_payments=payments), today=TODAY)
    assert SIGNAL_DIVIDEND_CUT_MAJOR not in _codes(result)
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK


def test_dividend_history_alerts_report_a_cut_after_subsequent_flat_payments() -> None:
    payments = (
        _pay(2025, 8, 1, 1.00),
        _pay(2025, 11, 1, 0.75),
        _pay(2026, 2, 1, 0.75),
        _pay(2026, 5, 1, 0.75),
        _pay(2026, 8, 1, 0.75),
    )
    alerts = dividend_history_alerts(_healthy(dividend_payments=payments), today=TODAY)
    cut = next(alert for alert in alerts if alert.title == "Dividend cut")
    assert cut.symbols == ("KO",)
    assert cut.observed_value == -25.0
    assert "01 Nov 2025" in cut.message
    assert any(alert.title == "No dividend increase in 12 months" for alert in alerts)


def test_dividend_history_alerts_compare_full_cycles_for_slowing_growth() -> None:
    payments = tuple(
        _pay(year, month, 1, amount)
        for year, amount in [(2023, 1.00), (2024, 1.20), (2025, 1.26), (2026, 1.30)]
        for month in (2, 5, 8, 11)
    )
    alerts = dividend_history_alerts(_healthy(dividend_payments=payments), today=TODAY)
    assert [alert.title for alert in alerts] == ["Dividend growth slowed"]
    growth = alerts[0]
    assert "from 8.3% to 3.6%" in growth.message
    assert "through 01 Aug 2026" in growth.message


def test_dividend_history_alerts_ignore_specials_duplicates_and_future_dates() -> None:
    payments = (
        _pay(2025, 8, 1, 0.95),
        _pay(2025, 11, 1, 0.95),
        _pay(2026, 2, 1, 1.00),
        _pay(2026, 2, 1, 4.00),
        _pay(2026, 3, 1, 2.50, frequency="special"),
        _pay(2026, 4, 1, 1.75),
        _pay(2026, 5, 1, 1.00),
        _pay(2026, 8, 1, 1.00),
        _pay(2026, 11, 1, 0.90),
    )
    assert dividend_history_alerts(_healthy(dividend_payments=payments), today=TODAY) == ()


def test_dividend_history_alerts_flag_overdue_data_without_inferring_a_cut_or_freeze() -> None:
    payments = tuple(_pay(2025, month, 1, 1.00) for month in (2, 5, 8, 11))
    alerts = dividend_history_alerts(_healthy(dividend_payments=payments), today=TODAY)
    assert [alert.title for alert in alerts] == ["Dividend update overdue"]
    assert "01 Nov 2025" in alerts[0].message

    resumed = (*payments, _pay(2026, 8, 1, 1.00))
    assert dividend_history_alerts(_healthy(dividend_payments=resumed), today=TODAY) == ()


def test_growth_streak_uses_regular_comparable_payouts() -> None:
    payments = tuple(
        _pay(year, month, 1, amount)
        for year, amount in [(2023, 1.0), (2024, 1.2), (2025, 1.26), (2026, 1.30)]
        for month in (2, 5, 8, 11)
    ) + (
        _pay(2026, 11, 1, 3.0),
        _pay(2026, 11, 15, 5.0, "special"),
        _pay(2027, 2, 1, 1.32),
    )
    evidence = _healthy(dividend_payments=payments)

    streak = dividend_growth_streak(evidence, today=date(2026, 12, 1))

    assert streak is not None
    assert streak.symbol == "KO"
    assert streak.increase_years == 3
    assert streak.annual_dividend_per_share == 5.2
    assert round(streak.year_over_year_pct, 2) == 3.17
    assert round(streak.streak_cagr_pct, 2) == 9.14
    assert streak.last_raise_ex_date == date(2026, 2, 1)
    assert any(
        alert.title == "Dividend growth slowed"
        for alert in dividend_history_alerts(evidence, today=date(2026, 12, 1))
    )


def test_growth_streak_requires_a_new_raise_in_each_year() -> None:
    payments = tuple(
        _pay(year, month, 1, 1.25 if (year, month) >= (2024, 11) else 1.0)
        for year in (2023, 2024, 2025)
        for month in (2, 5, 8, 11)
    )
    assert (
        dividend_growth_streak(_healthy(dividend_payments=payments), today=date(2025, 12, 1))
        is None
    )


def test_growth_streak_stops_at_missing_payouts_splits_or_stale_history() -> None:
    history = tuple(
        _pay(year, month, 1, amount)
        for year, amount in ((2023, 1.0), (2024, 1.10), (2025, 1.20))
        for month in (2, 5, 8, 11)
    )
    incomplete = tuple(item for item in history if item.ex_date != date(2024, 5, 1))
    split = history[:-4] + tuple(_pay(2025, month, 1, 2.2) for month in (2, 5, 8, 11))
    cut = history[:-1] + (_pay(2025, 11, 1, 1.15),)
    for payments in (incomplete, split, cut):
        assert (
            dividend_growth_streak(_healthy(dividend_payments=payments), today=date(2025, 12, 1))
            is None
        )
    assert dividend_growth_streak(_healthy(dividend_payments=history), today=TODAY) is None


def test_negative_dividend_growth_monitor_not_high() -> None:
    result = assess_holding_dividend_risk(_healthy(dividend_cagr_3y=-2.5), today=TODAY)
    assert result.risk_level is RiskLevel.MONITOR
    assert SIGNAL_DIVIDEND_CAGR_NEGATIVE in _codes(result)
    assert result.risk_level is not RiskLevel.HIGH_OBSERVED_RISK


def test_missing_financial_data_insufficient() -> None:
    result = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="XYZ",
            security_type=SecurityType.STANDARD,
            annual_dividend=1.0,
            data_as_of=date(2026, 6, 1),
            source_names=("yahoo",),
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.INSUFFICIENT_DATA
    assert SIGNAL_MISSING_CORE in _codes(result)
    assert "fcf_payout_ratio" in result.missing_fields
    assert result.risk_level is not RiskLevel.LOWER_OBSERVED_RISK


def test_stale_data_low_confidence() -> None:
    result = assess_holding_dividend_risk(
        _healthy(data_as_of=date(2025, 1, 1)),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.LOWER_OBSERVED_RISK
    assert result.confidence is ConfidenceLevel.LOW
    assert SIGNAL_DATA_STALE in _codes(result)


def test_freshness_warning_medium_confidence() -> None:
    result = assess_holding_dividend_risk(
        _healthy(data_as_of=date(2026, 1, 1)),
        today=TODAY,
    )
    assert result.confidence is ConfidenceLevel.MEDIUM
    assert SIGNAL_DATA_FRESHNESS_WARNING in _codes(result)


def test_missing_as_of_date_low_confidence() -> None:
    result = assess_holding_dividend_risk(_healthy(data_as_of=None), today=TODAY)
    assert result.confidence is ConfidenceLevel.LOW
    assert SIGNAL_MISSING_AS_OF in _codes(result)
    assert "document_updated_at" in result.missing_fields
    assert "fundamentals_period_end" in result.missing_fields


def test_reit_without_affo_special_analysis() -> None:
    result = assess_holding_dividend_risk(
        _healthy(
            symbol="O",
            security_type=SecurityType.REIT,
            sector="Real Estate",
            industry="REIT — Diversified",
            earnings_payout_ratio=140.0,
            fcf_payout_ratio=95.0,
            affo_payout_ratio=None,
            ffo_payout_ratio=None,
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.SPECIAL_ANALYSIS_REQUIRED
    assert SIGNAL_REIT_MISSING_AFFO_FFO in _codes(result)
    # Must not flag solely on high EPS payout.
    assert SIGNAL_EARNINGS_PAYOUT_CRITICAL not in _codes(result)


def test_reit_with_affo_uses_the_sector_payout_measure() -> None:
    result = assess_holding_dividend_risk(
        _healthy(security_type=SecurityType.REIT, affo_payout_ratio=115.0, fcf_payout_ratio=170.0),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert "AFFO payout is 115.0%" in result.summary
    assert result.observed_values["fcf_payout_ratio"] is None


def test_etf_special_analysis() -> None:
    result = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="SCHD",
            security_type=SecurityType.ETF_FUND,
            name="Schwab US Dividend Equity ETF",
            annual_dividend=1.2,
            earnings_payout_ratio=40.0,
            data_as_of=date(2026, 6, 1),
            source_names=("yahoo",),
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.SPECIAL_ANALYSIS_REQUIRED
    assert SIGNAL_UNSUPPORTED_TYPE in _codes(result)


def test_unknown_security_type_not_standard_model() -> None:
    result = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="???",
            security_type=SecurityType.UNKNOWN,
            annual_dividend=1.0,
            fcf_payout_ratio=50.0,
            data_as_of=date(2026, 6, 1),
        ),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.SPECIAL_ANALYSIS_REQUIRED
    assert SIGNAL_UNSUPPORTED_TYPE in _codes(result)


def test_zero_denominator_coverage() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=None, fcf_zero_or_undefined=True),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.MONITOR
    unknown = next(s for s in result.risk_signals if s.code == SIGNAL_ZERO_DENOMINATOR)
    assert unknown.observed_value is None


def test_conflicting_sources_fcf_priority() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=50.0, earnings_payout_ratio=140.0, dividend_coverage=0.7),
        today=TODAY,
    )
    assert SIGNAL_CONFLICTING_COVERAGE in _codes(result)
    assert SIGNAL_EARNINGS_PAYOUT_CRITICAL in _codes(result)
    # Healthy FCF with conflicting earnings → monitor, not automatic high-only on EPS.
    assert result.risk_level is RiskLevel.MONITOR
    assert result.confidence in {ConfidenceLevel.MEDIUM, ConfidenceLevel.HIGH}


def test_signal_order_independence() -> None:
    evidence = _healthy(
        fcf_payout_ratio=120.0,
        earnings_payout_ratio=125.0,
        dividend_coverage=0.8,
        dividend_cagr_3y=-1.0,
    )
    a = assess_holding_dividend_risk(evidence, today=TODAY)
    b = assess_holding_dividend_risk(evidence, today=TODAY)
    assert a.risk_level is b.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert _codes(a) == _codes(b)


def test_batch_assess_holdings() -> None:
    out = assess_holdings_dividend_risk(
        {"ko": _healthy(), "risky": _healthy(symbol="RISKY", fcf_payout_ratio=130.0)},
        today=TODAY,
    )
    assert out["KO"].risk_level is RiskLevel.LOWER_OBSERVED_RISK
    assert out["RISKY"].risk_level is RiskLevel.MONITOR


def test_portfolio_income_exposure_by_risk_level() -> None:
    ko = assess_holding_dividend_risk(_healthy(), today=TODAY)
    hi = assess_holding_dividend_risk(
        _healthy(
            symbol="HI", fcf_payout_ratio=130.0, earnings_payout_ratio=125.0, dividend_coverage=0.8
        ),
        today=TODAY,
    )
    miss = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="MISS", security_type=SecurityType.STANDARD, annual_dividend=1.0
        ),
        today=TODAY,
    )
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("KO", 400.0, sector="Staples", assessment=ko),
            PortfolioHoldingIncomeInput("HI", 300.0, sector="Energy", assessment=hi),
            PortfolioHoldingIncomeInput("MISS", 300.0, sector="Tech", assessment=miss),
        ]
    )
    assert portfolio.total_estimated_annual_income == 1000.0
    assert portfolio.income_by_risk_level[RiskLevel.LOWER_OBSERVED_RISK.value] == 400.0
    assert portfolio.income_by_risk_level[RiskLevel.HIGH_OBSERVED_RISK.value] == 300.0
    assert portfolio.income_by_risk_level[RiskLevel.INSUFFICIENT_DATA.value] == 300.0
    assert portfolio.income_elevated_risk == 300.0
    assert portfolio.holdings_by_risk_level[RiskLevel.HIGH_OBSERVED_RISK.value] == 1
    assert portfolio.high_risk_holdings_count == 1
    assert portfolio.elevated_holdings_count == 1
    assert portfolio.income_elevated_share_pct == 30.0
    assert portfolio.methodology_version == METHODOLOGY_VERSION


def test_company_concentration_monitor_and_high() -> None:
    ok = assess_holding_dividend_risk(_healthy(), today=TODAY)
    high = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("A", 300.0, sector="Tech", assessment=ok),
            PortfolioHoldingIncomeInput("B", 700.0, sector="Tech", assessment=ok),
        ]
    )
    # 70% single company → high concentration; sustainability still separate.
    assert high.company_concentration is ConcentrationLevel.HIGH
    assert high.largest_income_contributor is not None
    assert high.largest_income_contributor[0] == "B"

    mid = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("A", 300.0, sector="Tech", assessment=ok),
            PortfolioHoldingIncomeInput("B", 400.0, sector="Health", assessment=ok),
            PortfolioHoldingIncomeInput("C", 300.0, sector="Energy", assessment=ok),
        ]
    )
    assert mid.company_concentration is ConcentrationLevel.MONITOR
    assert mid.largest_income_contributor is not None
    assert mid.largest_income_contributor[2] == 40.0


def test_sector_concentration() -> None:
    ok = assess_holding_dividend_risk(_healthy(), today=TODAY)
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("A", 600.0, sector="Energy", assessment=ok),
            PortfolioHoldingIncomeInput("B", 400.0, sector="Tech", assessment=ok),
        ]
    )
    assert portfolio.sector_concentration is ConcentrationLevel.HIGH
    assert portfolio.largest_sector_income is not None
    assert portfolio.largest_sector_income[0] == "Energy"


def test_infer_security_type_heuristics() -> None:
    assert infer_security_type(name="Schwab Dividend ETF") is SecurityType.ETF_FUND
    assert infer_security_type(sector="Real Estate", industry="REIT — Retail") is SecurityType.REIT
    assert (
        infer_security_type(sector="Financial Services", industry="Banks — Diversified")
        is SecurityType.BANK_INSURER
    )
    assert infer_security_type(sector="Unknown", industry="Unknown") is SecurityType.UNKNOWN


def test_earnings_payout_critical_without_fcf() -> None:
    result = assess_holding_dividend_risk(
        _healthy(fcf_payout_ratio=None, earnings_payout_ratio=150.0, dividend_coverage=0.67),
        today=TODAY,
    )
    assert result.risk_level is RiskLevel.HIGH_OBSERVED_RISK
    assert SIGNAL_EARNINGS_PAYOUT_CRITICAL in _codes(result)


def test_labels_never_use_forbidden_words() -> None:
    result = assess_holding_dividend_risk(_healthy(), today=TODAY)
    forbidden = ("safe dividend", "guaranteed", "buy", "sell", "avoid")
    blob = " ".join(
        [result.risk_label, result.summary, *[s.message for s in result.risk_signals]]
    ).lower()
    for word in forbidden:
        assert word not in blob


def _alert_codes(alerts) -> set[str]:
    return {alert.code for alert in alerts}


def test_high_value_alerts_cut_fcf_concentration_insufficient_stale() -> None:
    cut_payments = (
        _pay(2024, 3, 1, 1.00),
        _pay(2024, 6, 1, 1.00),
        _pay(2024, 9, 1, 1.00),
        _pay(2024, 12, 1, 1.00),
        _pay(2025, 3, 1, 0.70),
        _pay(2025, 6, 1, 0.70),
        _pay(2025, 9, 1, 0.70),
        _pay(2025, 12, 1, 0.70),
    )
    cut = assess_holding_dividend_risk(
        _healthy(symbol="CUT", dividend_payments=cut_payments),
        today=TODAY,
    )
    fcf = assess_holding_dividend_risk(
        _healthy(symbol="FCF", fcf_payout_ratio=-5.0, fcf_periods=(-5.0, -2.0)),
        today=TODAY,
    )
    single_period = assess_holding_dividend_risk(
        _healthy(symbol="WATCH", fcf_payout_ratio=-5.0, fcf_periods=(-5.0, 2.0)),
        today=TODAY,
    )
    miss = assess_holding_dividend_risk(
        DividendRiskEvidence(
            symbol="MISS",
            security_type=SecurityType.STANDARD,
            annual_dividend=1.0,
            data_as_of=date(2026, 6, 1),
        ),
        today=TODAY,
    )
    stale = assess_holding_dividend_risk(
        _healthy(symbol="OLD", data_as_of=date(2025, 1, 1), dividend_yield=7.5),
        today=TODAY,
    )
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("CUT", 100.0, sector="Tech", assessment=cut),
            PortfolioHoldingIncomeInput("FCF", 100.0, sector="Energy", assessment=fcf),
            PortfolioHoldingIncomeInput("WATCH", 0.0, sector="Energy", assessment=single_period),
            PortfolioHoldingIncomeInput("MISS", 200.0, sector="Health", assessment=miss),
            PortfolioHoldingIncomeInput("OLD", 600.0, sector="Staples", assessment=stale),
        ]
    )
    alerts = build_high_value_dividend_risk_alerts(portfolio)
    codes = _alert_codes(alerts)
    assert ALERT_DIVIDEND_CUT_MAJOR in codes
    assert next(alert.symbols for alert in alerts if alert.code == ALERT_FCF_NEGATIVE) == ("FCF",)
    assert ALERT_COMPANY_INCOME_CONCENTRATION in codes  # OLD 60% + yield 7.5% > 6%
    assert ALERT_MATERIAL_INSUFFICIENT_DATA in codes
    assert ALERT_MATERIAL_STALE_EVIDENCE in codes
    for alert in alerts:
        blob = f"{alert.title} {alert.message}".lower()
        assert "buy" not in blob
        assert "sell" not in blob
        assert alert.methodology_version == METHODOLOGY_VERSION


def test_concentration_alert_requires_yield_above_6() -> None:
    ok = assess_holding_dividend_risk(_healthy(symbol="LOWY", dividend_yield=4.0), today=TODAY)
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("A", 300.0, sector="Tech", assessment=ok),
            PortfolioHoldingIncomeInput("LOWY", 700.0, sector="Tech", assessment=ok),
        ]
    )
    assert portfolio.company_concentration is ConcentrationLevel.HIGH
    assert portfolio.sector_concentration is ConcentrationLevel.HIGH
    alerts = build_high_value_dividend_risk_alerts(portfolio)
    codes = _alert_codes(alerts)
    assert ALERT_COMPANY_INCOME_CONCENTRATION not in codes
    assert ALERT_SECTOR_INCOME_CONCENTRATION not in codes


def test_concentration_alerts_fire_when_yield_above_6() -> None:
    hi = assess_holding_dividend_risk(_healthy(symbol="HIY", dividend_yield=7.2), today=TODAY)
    lo = assess_holding_dividend_risk(_healthy(symbol="LOY", dividend_yield=3.0), today=TODAY)
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("LOY", 300.0, sector="Energy", assessment=lo),
            PortfolioHoldingIncomeInput("HIY", 700.0, sector="Energy", assessment=hi),
        ]
    )
    assert portfolio.company_concentration is ConcentrationLevel.HIGH
    assert portfolio.sector_concentration is ConcentrationLevel.HIGH
    alerts = build_high_value_dividend_risk_alerts(portfolio)
    codes = _alert_codes(alerts)
    assert ALERT_COMPANY_INCOME_CONCENTRATION in codes
    assert ALERT_SECTOR_INCOME_CONCENTRATION in codes


def test_overdue_history_does_not_signal_a_cut_from_a_future_record() -> None:
    payments = (
        _pay(2025, 3, 1, 1.0),
        _pay(2025, 6, 1, 1.0),
        _pay(2025, 9, 1, 1.0),
        _pay(2025, 12, 1, 1.0),
        _pay(2026, 9, 1, 0.75),
    )
    evidence = _healthy(dividend_payments=payments)
    assessment = assess_holding_dividend_risk(evidence, today=TODAY)
    assert SIGNAL_DIVIDEND_CUT_MAJOR not in _codes(assessment)
    assert SIGNAL_DIVIDEND_CUT_MINOR not in _codes(assessment)
    assert [alert.title for alert in dividend_history_alerts(evidence, today=TODAY)] == [
        "Dividend update overdue"
    ]


def test_stale_immaterial_income_does_not_alert() -> None:
    ok = assess_holding_dividend_risk(_healthy(symbol="BIG"), today=TODAY)
    stale = assess_holding_dividend_risk(
        _healthy(symbol="TINY", data_as_of=date(2025, 1, 1)),
        today=TODAY,
    )
    portfolio = assess_portfolio_dividend_income_risk(
        [
            PortfolioHoldingIncomeInput("BIG", 970.0, sector="Tech", assessment=ok),
            PortfolioHoldingIncomeInput("TINY", 30.0, sector="Tech", assessment=stale),
        ]
    )
    # TINY is 3% < MATERIAL_INCOME_SHARE_PCT (5%) → no stale alert.
    alerts = build_high_value_dividend_risk_alerts(portfolio)
    assert ALERT_MATERIAL_STALE_EVIDENCE not in _alert_codes(alerts)
