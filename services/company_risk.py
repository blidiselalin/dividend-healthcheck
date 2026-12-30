"""High-priority company alerts from corroborating market-library fundamentals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from db.parsing import parse_optional_date
from services.clear_dividend_risk import (
    DEBT_TO_EBITDA_HIGH_MIN,
    EARNINGS_PAYOUT_HIGH_MIN_PCT,
    EARNINGS_PAYOUT_MONITOR_MIN_PCT,
    FCF_PAYOUT_HIGH_MIN_PCT,
    FCF_PAYOUT_MONITOR_MIN_PCT,
    INTEREST_COVERAGE_HIGH_MAX,
    SecurityType,
    infer_security_type,
)
from utils.json_safe import finite_float

_METRICS = {
    "revenue_growth": ("Revenue growth YoY", "%"),
    "earnings_growth": ("Earnings growth YoY", "%"),
    "fcf_growth": ("Free cash flow growth YoY", "%"),
    "operating_margin": ("Operating margin", "%"),
    "current_ratio": ("Current ratio", "x"),
    "quick_ratio": ("Quick ratio", "x"),
    "debt_to_ebitda": ("Debt/EBITDA", "x"),
    "interest_coverage": ("Interest coverage", "x"),
    "fcf_payout_ratio": ("Free-cash-flow payout", "%"),
    "payout_ratio": ("Earnings payout", "%"),
}
_MAX_REPORT_AGE_DAYS = 190


@dataclass(frozen=True)
class CompanyRiskAlert:
    reasons: tuple[str, ...]
    evidence: tuple[str, ...]
    period_end: date | None


def assess_company_risk(document: Any, *, today: date | None = None) -> CompanyRiskAlert | None:
    """Require several reported indicators before flagging an operating company."""
    security_type = infer_security_type(
        symbol=getattr(document, "symbol", None),
        sector=getattr(document, "sector", None),
        industry=getattr(document, "industry", None),
        name=getattr(document, "name", None),
    )
    if security_type not in {SecurityType.STANDARD, SecurityType.BANK_INSURER}:
        return None

    raw_period = getattr(document, "fundamentals_period_end", None) or getattr(
        document, "fundamentals_as_of", None
    )
    try:
        period_end = parse_optional_date(raw_period)
    except (ValueError, TypeError):
        return None
    reference = today or date.today()
    if period_end is not None and not 0 <= (reference - period_end).days <= _MAX_REPORT_AGE_DAYS:
        return None

    metric_keys = (
        ("revenue_growth", "earnings_growth")
        if security_type is SecurityType.BANK_INSURER
        else _METRICS
    )
    metrics = {
        key: number
        for key in metric_keys
        if not isinstance(raw := getattr(document, key, None), bool)
        and (number := finite_float(raw)) is not None
    }
    deterioration = {
        key
        for key, threshold in (
            ("revenue_growth", -10.0),
            ("earnings_growth", -20.0),
            ("fcf_growth", -25.0),
            ("operating_margin", -5.0),
        )
        if metrics.get(key, 0.0) <= threshold
    }
    findings: dict[str, set[str]] = {}

    if "revenue_growth" in deterioration and len(deterioration) > 1:
        findings["Operating deterioration"] = deterioration
    elif {"operating_margin", "earnings_growth"} <= deterioration:
        findings["Profitability pressure"] = deterioration

    if (
        0 <= metrics.get("current_ratio", 1.0) < 1.0
        and 0 <= metrics.get("quick_ratio", 1.0) < 0.8
        and deterioration
    ):
        findings["Liquidity pressure"] = deterioration | {"current_ratio", "quick_ratio"}

    if (
        metrics.get("debt_to_ebitda", 0.0) >= DEBT_TO_EBITDA_HIGH_MIN
        and metrics.get("interest_coverage", INTEREST_COVERAGE_HIGH_MAX)
        < INTEREST_COVERAGE_HIGH_MAX
    ):
        findings["Debt service pressure"] = {"debt_to_ebitda", "interest_coverage"}

    funding_indicators = {"revenue_growth", "operating_margin"}
    if "fcf_payout_ratio" in metrics:
        payout_key = "fcf_payout_ratio"
        payout_floor, payout_ceiling = FCF_PAYOUT_MONITOR_MIN_PCT, FCF_PAYOUT_HIGH_MIN_PCT
        funding_indicators.add("earnings_growth")
    else:
        payout_key = "payout_ratio"
        payout_floor, payout_ceiling = EARNINGS_PAYOUT_MONITOR_MIN_PCT, EARNINGS_PAYOUT_HIGH_MIN_PCT
        funding_indicators.add("fcf_growth")
    funding_weakness = deterioration & funding_indicators
    if (
        (finite_float(getattr(document, "annual_dividend", None)) or 0.0) > 0
        and payout_floor <= metrics.get(payout_key, 0.0) <= payout_ceiling
        and funding_weakness
    ):
        findings["Dividend funding pressure"] = funding_weakness | {payout_key}

    if not findings:
        return None
    used = set().union(*findings.values())
    return CompanyRiskAlert(
        reasons=tuple(findings),
        evidence=tuple(
            f"{label} {metrics[key]:.1f}{unit}"
            for key, (label, unit) in _METRICS.items()
            if key in used
        ),
        period_end=period_end,
    )
