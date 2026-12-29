"""Deterministic sector exposure from existing portfolio rows and screener results."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from data_ingestion.sp500_universe import SECTOR_TAXONOMY, normalize_sector, yahoo_ticker
from services.clear_dividend_risk import SecurityType, infer_security_type

if TYPE_CHECKING:
    from services.portfolio_details_service import PortfolioDetailRow

BALANCE_TOLERANCE_PP = 1.0
SECTOR_CONCENTRATION_PCT = 30.0
POSITION_CONCENTRATION_PCT = 20.0
FUND_ALLOCATION_LABEL = "ETFs and funds"
# Vanguard's USD London listing, including the portfolio alias normalized by yahoo_ticker.
_KNOWN_ACCUMULATING_FUNDS = frozenset({"VWRA.L"})
_ACCUMULATING_NAME = re.compile(r"\b(?:accumulating|accumulation)\b|\(acc\)|\bacc\.?$", re.I)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def validate_sector_targets(weights: Mapping[str, Any] | None) -> dict[str, float]:
    """Empty means no targets. Omitted sectors have zero target; never rescale input."""
    if not weights:
        return {}
    targets: dict[str, float] = {}
    for label, raw in weights.items():
        sector = normalize_sector(label)
        value = _number(raw)
        if sector == "Unknown" or sector in targets or value is None or not 0 <= value <= 100:
            raise ValueError("Use unique, recognized sectors with targets between 0% and 100%.")
        targets[sector] = value
    if not math.isclose(math.fsum(targets.values()), 100.0, abs_tol=0.01):
        raise ValueError("Sector targets must total 100%; omitted sectors have a 0% target.")
    return {sector: targets.get(sector, 0.0) for sector in SECTOR_TAXONOMY}


def holding_allocation_label(row: PortfolioDetailRow, industry: str | None = None) -> str:
    """Give funds their own allocation label even when the provider has no sector."""
    if (
        yahoo_ticker(row.ticker) in _KNOWN_ACCUMULATING_FUNDS
        or infer_security_type(
            symbol=row.ticker, sector=row.sector, industry=industry, name=row.company
        )
        is SecurityType.ETF_FUND
    ):
        return FUND_ALLOCATION_LABEL
    return (row.sector or "").strip() or "Unknown"


def holding_dividend_note(
    row: PortfolioDetailRow, allocation_label: str | None = None
) -> str | None:
    """Explain an accumulating or no-payout row without assuming future payments."""
    if (allocation_label or holding_allocation_label(row)) == FUND_ALLOCATION_LABEL and (
        yahoo_ticker(row.ticker) in _KNOWN_ACCUMULATING_FUNDS
        or _ACCUMULATING_NAME.search(row.company or "")
    ):
        return "Accumulating"
    if (
        row.has_dividend_income
        or row.dividend_sources
        or row.ex_dividend_date
        or row.dividend_pay_date
        or any(
            (_number(value) or 0) > 0 for value in (row.dividend_per_share, row.dividend_yield_pct)
        )
    ):
        return None
    return "No dividends recorded"


def _candidate(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    # Read only the screener's compact presentation fields, preserving its score/decision.
    ticker = str(raw.get("ticker") or "").strip()
    decision = str(raw.get("decision_label") or "").strip()
    valuation = str(raw.get("valuation_view") or "").strip()
    score = _number(raw.get("total_score"))
    if not ticker or decision not in {"Strong candidate", "Good candidate"} or score is None:
        return None
    if valuation.casefold() not in {
        "exceptional value",
        "fair value",
        "attractive",
    }:
        return None
    return {
        "ticker": yahoo_ticker(ticker),
        "sector": normalize_sector(raw.get("sector"), raw.get("industry")),
        "total_score": score,
        "dividend_yield_pct": _number(raw.get("dividend_yield_pct")),
        "dividend_cagr_5y": _number(raw.get("dividend_cagr_5y_pct")),
        "valuation": valuation,
        "decision": decision,
        "source_confidence": str(raw.get("source_confidence") or "Unknown"),
        "key_risk": str(
            raw.get("key_risks") or "Review dividend durability and valuation evidence."
        ),
    }


def _candidate_order(candidate: dict[str, Any]) -> tuple[int, int, float, str]:
    return (
        0 if candidate["decision"] == "Strong candidate" else 1,
        {"high": 0, "medium": 1, "low": 2}.get(candidate["source_confidence"].lower(), 3),
        -candidate["total_score"],
        candidate["ticker"],
    )


def _opportunities(
    sectors: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    screener_rows: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    candidates = [item for raw in (screener_rows or []) if (item := _candidate(raw))]
    candidates.sort(key=_candidate_order)
    holdings = {item["ticker"]: item for item in positions}
    opportunities = []
    for sector in sectors:
        if sector["status"] not in {"Missing", "Underweight"}:
            continue
        if sector["target_pct"] == 0:
            continue
        seen: set[str] = set()
        pool = []
        for candidate in candidates:
            ticker = candidate["ticker"]
            if candidate["sector"] != sector["sector"] or ticker in seen:
                continue
            seen.add(ticker)
            held = holdings.get(ticker)
            if held and held["sector"] != sector["sector"]:
                continue
            candidate = dict(candidate)
            candidate["action"] = "Review new position"
            if held:
                if (
                    candidate["decision"] != "Strong candidate"
                    or held["exposure_pct"] >= POSITION_CONCENTRATION_PCT
                    or sector["current_pct"] >= SECTOR_CONCENTRATION_PCT
                ):
                    continue
                candidate["action"] = "Add to existing holding"
            pool.append(candidate)
            if len(pool) == 3:
                break
        chosen = pool[0] if pool else None
        reason = (
            "Existing holding is a strong screener candidate within the concentration limits."
            if chosen and chosen["action"] == "Add to existing holding"
            else "The screener identifies an eligible new holding for sector diversification."
        )
        if not chosen:
            reason = (
                "Screener results are unavailable; wait for existing screener evidence."
                if screener_rows is None
                else "No candidate meets the decision, valuation and concentration checks."
            )
        opportunities.append(
            {
                "sector": sector["sector"],
                "status": sector["status"],
                "action": chosen["action"] if chosen else "Wait",
                "reason": reason,
                "key_risk": chosen["key_risk"]
                if chosen
                else "Sector coverage alone is not a reason to add a stock.",
                "candidates": pool,
            }
        )
    return opportunities


def _portfolio_positions(
    rows: Sequence[PortfolioDetailRow],
    industries: Mapping[str, str] | None,
    warnings: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], bool]:
    positions: dict[str, dict[str, Any]] = {}
    complete = True
    for row in rows:
        ticker = yahoo_ticker(row.ticker)
        shares = _number(row.shares)
        if shares == 0:
            continue
        value = _number(row.current_value)
        price = _number(row.current_price)
        if value is None and shares is not None and price is not None and price >= 0:
            value = shares * price
        industry = (industries or {}).get(row.ticker) or (industries or {}).get(ticker)
        label = holding_allocation_label(row, industry)
        sector = label if label == FUND_ALLOCATION_LABEL else normalize_sector(label, industry)
        item = {"ticker": ticker, "shares": shares, "sector": sector, "market_value": value}
        if ticker in positions:
            identical = all(value == positions[ticker][key] for key, value in item.items())
            complete = complete and identical
            detail = "counted once" if identical else "has conflicting data; percentages withheld"
            warnings.append(
                {
                    "code": "duplicate_ticker",
                    "message": f"{ticker}: duplicate position {detail}.",
                }
            )
            continue
        item["dividend_note"] = holding_dividend_note(row, label)
        positions[ticker] = item
        if (
            not ticker
            or shares is None
            or shares < 0
            or value is None
            or value < 0
            or not math.isfinite(value)
        ):
            complete = False
            item["market_value"] = None
            warnings.append(
                {
                    "code": "incomplete_market_value",
                    "message": (
                        f"{ticker or 'Unnamed holding'}: incomplete or unsupported market value; "
                        "percentages withheld."
                    ),
                }
            )
        if sector == "Unknown":
            warnings.append(
                {
                    "code": "unknown_sector",
                    "message": f"{ticker}: sector is unclassified; coverage is provisional.",
                }
            )
    return [positions[ticker] for ticker in sorted(positions)], complete


def build_sector_exposure(
    rows: Sequence[PortfolioDetailRow],
    *,
    target_weights: Mapping[str, Any] | None = None,
    screener_rows: Sequence[Mapping[str, Any]] | None = None,
    industries: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """JSON-safe response; missing valuations never use acquisition-cost estimates.

    Duplicate snapshots are counted once. Conflicts or incomplete valuations withhold
    percentages. Sector targets apply to direct stock value. Allocation weights apply
    to the whole portfolio, including funds.
    """
    warnings: list[dict[str, str]] = []
    targets = {}
    try:
        targets = validate_sector_targets(target_weights)
    except ValueError as exc:
        warnings.append({"code": "invalid_targets", "message": str(exc)})
    ordered_positions, complete = _portfolio_positions(rows, industries, warnings)
    known_value = math.fsum(item["market_value"] or 0.0 for item in ordered_positions)
    direct_stock_value = math.fsum(
        item["market_value"] or 0.0
        for item in ordered_positions
        if item["sector"] != FUND_ALLOCATION_LABEL
    )
    usable = complete and known_value > 0
    if complete and not usable:
        warnings.append(
            {
                "code": "zero_value",
                "message": "No positive portfolio value; exposure percentages are unavailable.",
            }
        )
    groups = dict.fromkeys(SECTOR_TAXONOMY, 0.0)
    for item in ordered_positions:
        sector = item["sector"]
        groups[sector] = groups.get(sector, 0.0) + (item["market_value"] or 0.0)
        item["exposure_pct"] = item["market_value"] / known_value * 100 if usable else None
        if usable and item["exposure_pct"] >= POSITION_CONCENTRATION_PCT:
            warnings.append(
                {
                    "code": "position_concentration",
                    "message": (
                        f"{item['ticker']} is {item['exposure_pct']:.1f}% of portfolio value "
                        f"(review at {POSITION_CONCENTRATION_PCT:g}%)."
                    ),
                }
            )
    sectors = []
    for sector, value in groups.items():
        current = value / known_value * 100 if usable else None
        stock_weight = (
            value / direct_stock_value * 100
            if usable and direct_stock_value > 0 and sector in SECTOR_TAXONOMY
            else None
        )
        target = targets.get(sector) if targets else None
        gap = stock_weight - target if stock_weight is not None and target is not None else None
        status = None
        if stock_weight is not None:
            if value == 0:
                status = "Missing"
            elif gap is not None:
                status = "Balanced"
                if gap < -BALANCE_TOLERANCE_PP:
                    status = "Underweight"
                elif gap > BALANCE_TOLERANCE_PP:
                    status = "Overweight"
        sectors.append(
            {
                "sector": sector,
                "market_value": value if complete else None,
                "current_pct": current,
                "direct_stock_pct": stock_weight,
                "target_pct": target,
                "gap_pp": gap,
                "status": status,
            }
        )
        if (
            sector in SECTOR_TAXONOMY
            and current is not None
            and current >= SECTOR_CONCENTRATION_PCT
        ):
            warnings.append(
                {
                    "code": "sector_concentration",
                    "message": (
                        f"{sector} is {current:.1f}% of portfolio value "
                        f"(review at {SECTOR_CONCENTRATION_PCT:g}%)."
                    ),
                }
            )
    total_pct = math.fsum(item["current_pct"] for item in sectors) if usable else None
    if total_pct is not None and not math.isclose(total_pct, 100.0, abs_tol=0.01):
        raise ValueError("Sector exposures do not total 100%.")
    covered = [
        item for item in sectors if item["sector"] in SECTOR_TAXONOMY and groups[item["sector"]] > 0
    ]
    held_sectors = (
        {sector for sector, value in groups.items() if value > 0}
        if complete
        else {item["sector"] for item in ordered_positions}
    )
    largest = max(covered, key=lambda item: item["market_value"], default=None) if usable else None
    return {
        "portfolio_value": known_value if complete else None,
        "known_market_value": known_value,
        "valuation_complete": complete,
        "sectors_covered": len(held_sectors.intersection(SECTOR_TAXONOMY)),
        "sector_count": len(SECTOR_TAXONOMY),
        "missing_sectors": [sector for sector in SECTOR_TAXONOMY if sector not in held_sectors],
        "lowest_exposure_sectors": [
            item["sector"]
            for item in sorted(covered, key=lambda item: (groups[item["sector"]], item["sector"]))[
                :3
            ]
        ]
        if usable
        else [],
        "largest_sector": largest or {},
        "sectors": sectors,
        "positions": ordered_positions,
        "has_targets": bool(targets),
        "allocation_total_pct": total_pct,
        "opportunities": _opportunities(sectors, ordered_positions, screener_rows)
        if usable
        else [],
        "warnings": warnings,
    }
