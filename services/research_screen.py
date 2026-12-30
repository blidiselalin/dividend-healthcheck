"""
Dividend-growth research screen.

Ranks a shortlist from the shared market library. The model may interpret
and score. It may not invent missing financial fields, and it does not
write portfolio holdings.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from db.parsing import parse_optional_date

if TYPE_CHECKING:
    from services.portfolio_details_service import PortfolioDetailRow

logger = logging.getLogger(__name__)

SCREEN_COLUMNS: tuple[str, ...] = (
    "week_start",
    "week_end",
    "rank",
    "ticker",
    "company_name",
    "exchange",
    "sector",
    "industry",
    "currency",
    "market_cap_usd",
    "price_usd",
    "dividend_yield_pct",
    "annual_dividend_per_share_usd",
    "payout_ratio_pct",
    "fcf_payout_ratio_pct",
    "dividend_growth_years",
    "dividend_cagr_5y_pct",
    "revenue_growth_5y_cagr_pct",
    "eps_growth_5y_cagr_pct",
    "fcf_growth_5y_cagr_pct",
    "price_cagr_5y_pct",
    "total_return_5y_pct",
    "forward_eps_growth_pct",
    "pe_ttm",
    "pe_forward",
    "peg_ratio",
    "price_to_fcf",
    "ev_to_ebitda",
    "roe_pct",
    "net_debt_to_ebitda",
    "debt_to_equity",
    "price_change_1y_pct",
    "relative_strength_vs_sp500_1y_pct",
    "distance_from_52w_high_pct",
    "portfolio_phase",
    "drip_suitability",
    "historical_growth_view",
    "valuation_view",
    "dividend_safety_view",
    "next_period_upside_view",
    "historical_growth_score",
    "dividend_quality_score",
    "business_growth_outlook_score",
    "valuation_score",
    "next_period_upside_score",
    "financial_strength_score",
    "sector_diversification_score",
    "total_score",
    "decision_label",
    "decision_reason",
    "key_risks",
    "primary_source",
    "secondary_source",
    "source_confidence",
    "data_as_of",
)

_MIN_MARKET_CAP = 2_000_000_000
_PROMPT_PATH = Path(__file__).with_name("research_screen_prompt.txt")
_SCORE_LIMITS = {
    "historical_growth_score": 15,
    "dividend_quality_score": 20,
    "business_growth_outlook_score": 15,
    "valuation_score": 25,
    "next_period_upside_score": 10,
    "financial_strength_score": 10,
    "sector_diversification_score": 5,
}
_LABELS = {
    "valuation_view": {
        "Insufficient evidence",
        "Exceptional Value",
        "Attractive",
        "Fair Value",
        "Slightly Expensive",
        "Expensive",
    },
    "decision_label": {
        "Strong candidate",
        "Good candidate",
        "Watchlist only",
        "Opportunistic buy only",
        "Avoid for now",
    },
    "portfolio_phase": {
        "Phase 1 - Stability/Income",
        "Phase 2 - Dividend Growth/Capital Gains",
        "Opportunistic Dip Buy",
    },
    "drip_suitability": {"Strong", "Moderate", "Weak"},
}
ASSESSMENT_COLUMNS = (
    "ticker",
    *SCREEN_COLUMNS[34:47],
    "decision_label",
    "decision_reason",
    "key_risks",
)


def screen_prompt() -> str:
    return _PROMPT_PATH.read_text(encoding="utf-8")


def _candidate_exclusion(document: Any, *, as_of: date) -> str | None:
    name = str(getattr(document, "name", "") or "").lower()
    if any(word in name for word in ("etf", "fund", "preferred", "acquisition corp", "spac")):
        return "Non-common security"
    symbol = str(getattr(document, "symbol", "") or "").upper()
    exchange = str(getattr(document, "exchange", "") or "").upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol):
        return "Invalid ticker"
    if exchange not in {"NYSE", "NASDAQ", "NYQ", "NMS", "NGM", "NCM", "ASE", "AMEX"}:
        return "Unsupported or missing exchange"
    cap = _num(getattr(document, "market_cap", None))
    price = _num(getattr(document, "current_price", None))
    if cap is None or cap <= _MIN_MARKET_CAP:
        return "Market cap missing or not above $2B"
    if price is None or price <= 0:
        return "Price missing or not positive"
    dividend = _dividend_yield(document)
    if dividend is None or dividend <= 0:
        return "Dividend yield missing or not positive"
    if getattr(document, "currency", "USD") != "USD":
        return "Unsupported or missing currency"
    try:
        snapshot = parse_optional_date(getattr(document, "last_updated", None))
    except (ValueError, TypeError):
        return "Invalid snapshot date"
    if snapshot is None or not 0 <= (as_of - snapshot).days <= 7:
        return "Missing, stale or future-dated snapshot"
    return None


def prescreen_evidence(
    document: Any, *, as_of: date | None = None
) -> tuple[int, int, list[str], list[str], list[str]]:
    """Rank disclosed indicators only; this is not a valuation or investment score."""
    packet = candidate_packet(document, as_of=as_of)
    points = 0
    known = 0
    positives: list[str] = []
    needs_review: list[str] = []
    missing: list[str] = []
    checks = (
        ("dividend_cagr_5y_pct", 20, lambda value: value >= 8),
        ("dividend_growth_years", 10, lambda value: value >= 10),
        ("payout_ratio_pct", 10, lambda value: 0 <= value < 50),
        ("fcf_payout_ratio_pct", 10, lambda value: 0 <= value < 60),
        ("revenue_growth_yoy_pct", 5, lambda value: value > 0),
        ("eps_growth_yoy_pct", 5, lambda value: value > 0),
        ("fcf_growth_yoy_pct", 5, lambda value: value > 0),
        ("roe_pct", 5, lambda value: value > 0),
        ("debt_to_ebitda", 5, lambda value: 0 <= value <= 3),
        ("total_return_5y_pct", 5, lambda value: value > 0),
    )
    sector = str(packet.get("sector") or "").lower()
    industry = str(packet.get("industry") or "").lower()
    for name, weight, qualifies in checks:
        value = _num(packet.get(name))
        if name == "debt_to_ebitda" and ("real estate" in sector or "reit" in industry):
            value = None
        if value is None:
            missing.append(name)
        else:
            known += 1
            if qualifies(value):
                points += weight
                positives.append(f"{name}={value:g}")
            else:
                needs_review.append(f"{name}={value:g}")
    return points, known, positives, needs_review, missing


def prepare_sp500_screen(
    *, on_progress: Callable[[float, str], None] | None = None
) -> tuple[list[Any], dict[str, Any]]:
    """Fetch a run-time index snapshot, evaluate every constituent, and report gaps."""
    from collections import Counter
    from datetime import datetime, timezone

    from data_ingestion.sp500_universe import (
        _BUNDLED_REPO_PATH,
        DEFAULT_CACHE_PATH,
        fetch_sp500_constituent_snapshot,
        get_sp500_symbols,
        load_cached_symbols,
        yahoo_ticker,
    )
    from services.shared_market_db import load_documents

    if on_progress:
        on_progress(0.02, "Refreshing S&P 500 constituents…")
    run_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot_at = "unknown"
    source = "Cached or bundled S&P list"
    live = False
    try:
        membership = fetch_sp500_constituent_snapshot()
        symbols = sorted({yahoo_ticker(symbol) for symbol in membership["symbols"]})
        source = str(membership["source"])
        snapshot_at = membership["source_updated_at"].isoformat(timespec="seconds")
        live = source == "Wikipedia"
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not refresh S&P constituents: %s", type(exc).__name__)
        symbols = sorted({yahoo_ticker(symbol) for symbol in get_sp500_symbols() if symbol})

    if snapshot_at == "unknown":
        for path in (DEFAULT_CACHE_PATH, _BUNDLED_REPO_PATH):
            try:
                cached = load_cached_symbols(path, enforce_ttl=False)
                if cached and set(cached) == set(symbols):
                    value = json.loads(path.read_text(encoding="utf-8")).get("updated")
                    if value:
                        snapshot_at = datetime.fromisoformat(str(value)).isoformat(
                            timespec="seconds"
                        )
                    break
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue

    if on_progress:
        on_progress(0.07, f"Loading market data for {len(symbols)} index tickers…")
    documents = load_documents(symbols)
    documents = {str(key).upper(): value for key, value in documents.items()}
    exclusions: dict[str, str] = {}
    ranked: list[tuple[Any, dict[str, Any]]] = []
    screen_date = date.today()
    for symbol in symbols:
        document = documents.get(symbol)
        if document is None:
            exclusions[symbol] = "No market document"
            continue
        if str(getattr(document, "symbol", "")).upper() != symbol:
            exclusions[symbol] = "Ticker does not match market document"
            continue
        reason = _candidate_exclusion(document, as_of=screen_date)
        if reason:
            exclusions[symbol] = reason
            continue
        points, known, positives, needs_review, missing = prescreen_evidence(
            document, as_of=screen_date
        )
        evidence = {
            "ticker": symbol,
            "company": str(getattr(document, "name", "") or ""),
            "sector": str(getattr(document, "sector", "") or ""),
            "dividend_yield_pct": _dividend_yield(document),
            "dividend_cagr_5y_pct": _num(getattr(document, "dividend_cagr_5y", None)),
            "pre_screen_points": points,
            "known_factors": known,
            "supporting_factors": ", ".join(positives),
            "factors_to_review": ", ".join(needs_review),
            "missing_or_not_applicable": ", ".join(missing),
        }
        ranked.append((document, evidence))
    ranked.sort(
        key=lambda item: (
            -item[1]["pre_screen_points"],
            -item[1]["known_factors"],
            item[1]["ticker"],
        )
    )
    candidates = [document for document, _ in ranked]
    report: dict[str, Any] = {
        "symbols": symbols,
        "constituent_source": source,
        "constituents_live": live,
        "snapshot_at": snapshot_at,
        "run_at": run_at,
        "as_of_date": screen_date.isoformat(),
        "universe_count": len(symbols),
        "library_count": len(symbols)
        - sum(reason == "No market document" for reason in exclusions.values()),
        "eligible_count": len(candidates),
        "excluded_counts": dict(Counter(exclusions.values())),
        "exclusions": exclusions,
        "prescreen": [evidence for _, evidence in ranked],
    }
    return candidates, report


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _library_growth_rates(document: Any) -> tuple[float | None, float | None, float | None]:
    return (
        _num(getattr(document, "revenue_growth", None)),
        _num(getattr(document, "earnings_growth", None)),
        _num(getattr(document, "fcf_growth", None)),
    )


def _operating_growth(
    revenue: float | None, earnings: float | None, period: date | None, today: date
) -> str:
    if period is not None and not 0 <= (today - period).days <= 190:
        return "Older report" if period < today else "Invalid report date"
    if revenue is None or earnings is None:
        return "Data incomplete"
    if revenue > 0 and earnings > 0:
        return "Both growing"
    if revenue < 0 and earnings < 0:
        return "Both declining"
    return "Mixed or flat"


def _library_date(value: Any) -> date | None:
    with suppress(TypeError, ValueError):
        return parse_optional_date(value)
    return None


def owned_company_growth(
    holdings: Sequence[PortfolioDetailRow],
    documents: Mapping[str, Any],
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Compare stored business results for open positions without ranking investments."""
    from services.clear_dividend_risk import SecurityType, infer_security_type

    reference = today or date.today()
    records = []
    for holding in holdings:
        doc = documents.get(holding.ticker)
        sector = getattr(doc, "sector", None) or holding.sector
        security = infer_security_type(
            symbol=holding.ticker,
            sector=sector,
            industry=getattr(doc, "industry", None),
            name=getattr(doc, "name", None) or holding.company,
        )
        revenue, earnings, cash_flow = _library_growth_rates(doc)
        period = _library_date(
            getattr(doc, "fundamentals_period_end", None)
            or getattr(doc, "fundamentals_as_of", None)
        )
        if security is SecurityType.ETF_FUND:
            trend = "Fund"
            revenue = earnings = cash_flow = None
        elif security is SecurityType.REIT:
            trend = "REIT · review FFO"
            cash_flow = None
        else:
            trend = _operating_growth(revenue, earnings, period, reference)
            if security is SecurityType.BANK_INSURER:
                cash_flow = None

        forward_pe = (
            None if security is SecurityType.ETF_FUND else _num(getattr(doc, "forward_pe", None))
        )
        records.append(
            {
                "Ticker": holding.ticker,
                "Business trend": trend,
                "Revenue YoY %": revenue,
                "Earnings YoY %": earnings,
                "FCF YoY %": cash_flow,
                "Market value USD": _num(holding.current_value),
                "Forward P/E": forward_pe if forward_pe is not None and forward_pe > 0 else None,
                "1Y price %": holding.change_365d_pct,
                "Company": holding.company or holding.ticker,
                "Sector": sector,
                "Report period": period,
                "Library updated": _library_date(getattr(doc, "last_updated", None)),
            }
        )
    return records


def _dividend_yield(document: Any) -> float | None:
    stored = _num(getattr(document, "dividend_yield", None))
    if stored is not None and stored <= 0:
        return stored
    annual = _num(getattr(document, "annual_dividend", None))
    price = _num(getattr(document, "current_price", None))
    if annual is not None and annual >= 0 and price is not None and price > 0:
        return round(annual / price * 100, 4)
    return stored


def candidate_packet(document: Any, *, as_of: date | None = None) -> dict[str, Any]:
    """Stored library fields only. Missing metrics stay absent."""
    high = _num(getattr(document, "fifty_two_week_high", None))
    price = _num(getattr(document, "current_price", None))
    screen_date = as_of or date.today()
    snapshot_date = parse_optional_date(getattr(document, "last_updated", None))
    if snapshot_date and snapshot_date > screen_date:
        raise ValueError(f"{document.symbol}: snapshot was not available on the requested date.")
    price_return = _num(getattr(document, "price_return_5y", None))
    price_cagr = None
    if price_return is not None and price_return > -100:
        price_cagr = round(((1 + price_return / 100) ** (1 / 5) - 1) * 100, 4)
    distance = None
    if high and price and float(high) > 0:
        distance = round((float(price) / float(high) - 1) * 100, 2)
    revenue, earnings, cash_flow = _library_growth_rates(document)
    packet = {
        "ticker": getattr(document, "symbol", None),
        "company_name": getattr(document, "name", None),
        "exchange": getattr(document, "exchange", None),
        "sector": getattr(document, "sector", None),
        "industry": getattr(document, "industry", None),
        "currency": "USD",
        "market_cap_usd": _num(getattr(document, "market_cap", None)),
        "price_usd": _num(price),
        "dividend_yield_pct": _dividend_yield(document),
        "annual_dividend_per_share_usd": _num(getattr(document, "annual_dividend", None)),
        "payout_ratio_pct": _num(getattr(document, "payout_ratio", None)),
        "fcf_payout_ratio_pct": _num(getattr(document, "fcf_payout_ratio", None)),
        "dividend_growth_years": _num(getattr(document, "dividend_streak_years", None)),
        "dividend_cagr_5y_pct": _num(getattr(document, "dividend_cagr_5y", None)),
        "revenue_growth_yoy_pct": revenue,
        "eps_growth_yoy_pct": earnings,
        "fcf_growth_yoy_pct": cash_flow,
        "price_cagr_5y_pct": price_cagr,
        "total_return_5y_pct": _num(getattr(document, "total_return_5y", None)),
        "pe_ttm": _num(getattr(document, "pe_ratio", None)),
        "pe_forward": _num(getattr(document, "forward_pe", None)),
        "peg_ratio": _num(getattr(document, "peg_ratio", None)),
        "ev_to_ebitda": _num(getattr(document, "ev_ebitda", None)),
        "roe_pct": _num(getattr(document, "roe", None)),
        "debt_to_equity": _num(getattr(document, "debt_to_equity", None)),
        "debt_to_ebitda": _num(getattr(document, "debt_to_ebitda", None)),
        "price_change_1y_pct": _num(getattr(document, "price_return_1y", None)),
        "distance_from_52w_high_pct": distance,
        "data_as_of": snapshot_date.isoformat() if snapshot_date else "",
        "confidence_limit": "Medium"
        if snapshot_date and (screen_date - snapshot_date).days <= 7
        else "Low",
        "secondary_source": "Stored market library: "
        + str(getattr(getattr(document, "source", None), "value", "unknown")),
        "evidence_limitations": (
            "Snapshot update date; quote timestamp and financial reporting periods are unverified. "
            "Primary filing citations are unavailable."
        ),
        "source": str(getattr(getattr(document, "source", None), "value", None) or "library"),
        "business_description": str(getattr(document, "description", "") or "")[:1500],
    }
    sector = str(packet["sector"] or "").lower()
    industry = str(packet["industry"] or "").lower()
    if "bank" in industry or "insurance" in industry:
        for field in (
            "fcf_payout_ratio_pct",
            "ev_to_ebitda",
            "debt_to_ebitda",
            "debt_to_equity",
        ):
            packet.pop(field, None)
    if "reit" in industry or "real estate" in sector:
        packet.pop("fcf_payout_ratio_pct", None)
    if packet.get("dividend_cagr_5y_pct") is not None:
        packet["data_warnings"] = (
            "Stored dividend growth may include special payments or split effects; "
            "verify the history."
        )
    stored_yield = _num(getattr(document, "dividend_yield", None))
    calculated_yield = _num(packet["dividend_yield_pct"])
    if (
        stored_yield is not None
        and calculated_yield is not None
        and abs(stored_yield - calculated_yield) > 1
    ):
        packet["data_warnings"] = (
            str(packet.get("data_warnings") or "")
            + " Stored yield conflicts with annual dividend/price; calculated yield used."
        ).strip()
    return {key: value for key, value in packet.items() if value is not None}


def screen_user_message(candidates: list[Any], *, as_of: date | None = None) -> str:
    if len(candidates) != 1:
        raise ValueError("Each model request must review exactly one ticker.")
    packet = candidate_packet(candidates[0], as_of=as_of)
    packet["business_description"] = packet.get("business_description", "")[:600]
    for field in ("source", "secondary_source", "evidence_limitations", "currency"):
        packet.pop(field, None)
    return (
        "Assess this ticker using only authoritative INPUT_DATA. Return JSON rows with "
        "at most one assessment; use an empty array if evidence is insufficient.\nINPUT_DATA:\n"
        + json.dumps(packet, separators=(",", ":"), default=str)
    )


@dataclass(frozen=True)
class LlmTarget:
    url: str
    model: str
    api_key: str
    kind: str


def _chat_url(url: str) -> str:
    cleaned = url.rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return cleaned + "/chat/completions"


def resolve_llm_target() -> LlmTarget | None:
    """Local OpenAI-compatible endpoint first, then a configured cloud endpoint."""
    local = os.environ.get("DIVIDENDSCOPE_LOCAL_LLM_URL", "").strip()
    if local:
        return LlmTarget(
            url=_chat_url(local),
            model=os.environ.get("DIVIDENDSCOPE_LOCAL_LLM_MODEL", "llama3.1").strip(),
            api_key=os.environ.get("DIVIDENDSCOPE_LOCAL_LLM_API_KEY", "").strip(),
            kind="local",
        )
    cloud = os.environ.get("DIVIDENDSCOPE_LLM_API_URL", "").strip()
    if cloud:
        cloud_key = os.environ.get("DIVIDENDSCOPE_LLM_API_KEY", "").strip()
        if not cloud_key:
            return None
        model = os.environ.get("DIVIDENDSCOPE_LLM_MODEL") or os.environ.get(
            "DIVIDENDSCOPE_CHATBOT_MODEL", ""
        )
        return LlmTarget(url=_chat_url(cloud), model=model.strip(), api_key=cloud_key, kind="cloud")
    hf_key = (os.environ.get("HUGGINGFACE_API_KEY") or os.environ.get("HF_TOKEN") or "").strip()
    if hf_key:
        model = (
            os.environ.get("DIVIDENDSCOPE_LLM_MODEL")
            or os.environ.get("DIVIDENDSCOPE_CHATBOT_MODEL")
            or "meta-llama/Llama-3.1-8B-Instruct"
        )
        return LlmTarget(
            url="https://router.huggingface.co/v1/chat/completions",
            model=model.strip(),
            api_key=hf_key,
            kind="cloud",
        )
    return None


def parse_screen_csv(text: str) -> list[dict[str, str]]:
    """Parse the model CSV. Raises ValueError when the header is not the schema."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = [line for line in cleaned.splitlines() if not line.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    reader = csv.DictReader(io.StringIO(cleaned))
    header = tuple(reader.fieldnames or ())
    if header != SCREEN_COLUMNS:
        raise ValueError("Screen CSV header does not match the 55-column schema")
    rows = []
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError("Every CSV row must contain exactly 55 fields.")
        if not any((value or "").strip() for value in row.values()):
            continue
        rows.append({column: (row.get(column) or "").strip() for column in SCREEN_COLUMNS})
    symbols = [row["ticker"].upper() for row in rows]
    if len(rows) > 10 or len(symbols) != len(set(symbols)) or any(not symbol for symbol in symbols):
        raise ValueError("Return at most 10 unique supplied tickers.")
    return rows


def validate_screen_rows(
    rows: list[dict[str, str]], candidates: list[Any], *, as_of: date | None = None
) -> None:
    """Reject invented metrics/tickers, inconsistent scores and unsupported confidence."""
    screen_date = as_of or date.today()
    packets = {
        str(doc.symbol).upper(): candidate_packet(doc, as_of=screen_date) for doc in candidates
    }
    for rank, row in enumerate(rows, 1):
        packet = packets.get(row["ticker"].upper())
        if packet is None or _num(row["rank"]) != rank:
            raise ValueError("Screen ranks or tickers do not match the supplied universe.")
        _validate_evidence(row, packet, screen_date)
        scores = [_num(row[key]) for key in _SCORE_LIMITS]
        if any(
            value is None or not 0 <= value <= maximum
            for value, maximum in zip(scores, _SCORE_LIMITS.values(), strict=True)
        ):
            raise ValueError("Screen component scores are missing or outside their limits.")
        total = _num(row["total_score"])
        if total is None or not math.isclose(
            math.fsum(value for value in scores if value is not None), total, abs_tol=0.01
        ):
            raise ValueError("Total score does not equal the seven component scores.")
        if any(row[key] not in labels for key, labels in _LABELS.items()):
            raise ValueError(
                "The screen returned an unsupported decision, valuation or role label."
            )
        if (
            row["valuation_view"] != "Insufficient evidence"
            or _num(row["valuation_score"]) != 0
            or _num(row["next_period_upside_score"]) != 0
            or _num(row["business_growth_outlook_score"]) != 0
            or _num(row["sector_diversification_score"]) != 0
            or row["decision_label"] not in {"Watchlist only", "Avoid for now"}
        ):
            raise ValueError(
                "The snapshot cannot support a fair-value or forward-upside recommendation."
            )
        if not row["decision_reason"] or not row["key_risks"]:
            raise ValueError("Each ranked stock needs a decision reason and key risks.")
        if row["source_confidence"] != "Medium" or packet["confidence_limit"] == "Low":
            raise ValueError(
                "The screen's source confidence is unsupported by the stored evidence."
            )


def _validate_evidence(row: dict[str, str], packet: dict[str, Any], screen_date: date) -> None:
    for field in SCREEN_COLUMNS[9:34]:
        raw = row[field]
        if not raw and field not in {"market_cap_usd", "price_usd"}:
            continue
        value, supplied = _num(raw), _num(packet.get(field))
        if (
            value is None
            or supplied is None
            or not math.isclose(value, supplied, rel_tol=1e-6, abs_tol=0.01)
        ):
            raise ValueError(f"{row['ticker']}: {field} is absent from or differs from INPUT_DATA.")
    for field in (
        "company_name",
        "exchange",
        "sector",
        "industry",
        "currency",
        "data_as_of",
        "secondary_source",
    ):
        if row[field] != str(packet.get(field) or ""):
            raise ValueError(f"{row['ticker']}: {field} must match the stored evidence.")
    start = screen_date - timedelta(days=screen_date.weekday())
    if row["week_start"] != start.isoformat() or row["week_end"] != screen_date.isoformat():
        raise ValueError("Screen dates must match this run's point-in-time context.")
    if row["primary_source"]:
        raise ValueError("Primary filing citations are unavailable in this input snapshot.")


def _message_text(payload: Any) -> str:
    if isinstance(payload, dict):
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str):
                return content
        generated = payload.get("generated_text")
        if isinstance(generated, str):
            return generated
    return ""


def request_screen_csv(
    candidates: list[Any],
    *,
    target: LlmTarget,
    timeout: int = 60,
    as_of: date | None = None,
) -> str:
    """Assess one ticker; assemble financial fields and CSV in deterministic code."""
    import requests

    screen_date = as_of or date.today()
    user_message = screen_user_message(candidates, as_of=screen_date)
    packet = candidate_packet(candidates[0], as_of=screen_date)
    if packet["confidence_limit"] != "Medium":
        raise ValueError("A recent dated snapshot is required before reviewing this ticker.")
    properties: dict[str, Any] = {
        column: {"type": "string", "maxLength": 300} for column in ASSESSMENT_COLUMNS
    }
    for column, labels in _LABELS.items():
        properties[column]["enum"] = sorted(labels)
    properties["ticker"]["enum"] = [packet["ticker"]]
    properties["valuation_view"]["enum"] = ["Insufficient evidence"]
    properties["valuation_score"]["enum"] = ["0"]
    properties["business_growth_outlook_score"]["enum"] = ["0"]
    properties["next_period_upside_score"]["enum"] = ["0"]
    properties["sector_diversification_score"]["enum"] = ["0"]
    properties["decision_label"]["enum"] = ["Watchlist only", "Avoid for now"]
    body = {
        "model": target.model,
        "temperature": 0.1,
        "max_tokens": 1200,
        "messages": [
            {"role": "system", "content": screen_prompt()},
            {"role": "user", "content": user_message},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "single_stock_review",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "rows": {
                            "type": "array",
                            "maxItems": 1,
                            "items": {
                                "type": "object",
                                "properties": properties,
                                "required": list(ASSESSMENT_COLUMNS),
                                "additionalProperties": False,
                            },
                        }
                    },
                    "required": ["rows"],
                    "additionalProperties": False,
                },
            },
        },
    }
    if target.url == "https://openrouter.ai/api/v1/chat/completions":
        body["reasoning"] = {"enabled": False, "exclude": True}
        body["provider"] = {"require_parameters": True}
    headers = {"Content-Type": "application/json"}
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"
    response = requests.post(target.url, headers=headers, json=body, timeout=timeout)
    response.raise_for_status()
    payload = json.loads(_message_text(response.json()))
    if not isinstance(payload, dict) or set(payload) != {"rows"}:
        raise ValueError("The model must return a rows object for one ticker.")
    assessments = payload["rows"]
    if (
        not isinstance(assessments, list)
        or len(assessments) > 1
        or any(
            not isinstance(row, dict)
            or set(row) != set(ASSESSMENT_COLUMNS)
            or any(not isinstance(value, str) or len(value) > 300 for value in row.values())
            for row in assessments
        )
    ):
        raise ValueError("Return at most one row with exactly the assessment string fields.")
    rows = []
    for assessment in assessments:
        if assessment["ticker"] != packet["ticker"]:
            raise ValueError("The returned ticker differs from the requested ticker.")
        if assessment["sector_diversification_score"] != "0":
            raise ValueError("Portfolio diversification cannot be assessed from one stock.")
        row = {column: str(packet.get(column, "")) for column in SCREEN_COLUMNS}
        row.update(assessment)
        row.update(
            rank="1",
            week_start=(screen_date - timedelta(days=screen_date.weekday())).isoformat(),
            week_end=screen_date.isoformat(),
            source_confidence=packet["confidence_limit"],
            total_score=format(
                math.fsum(_num(assessment[key]) or 0 for key in _SCORE_LIMITS), ".10g"
            ),
        )
        rows.append(row)
    validate_screen_rows(rows, candidates, as_of=screen_date)
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=SCREEN_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def run_screen(
    candidates: list[Any],
    *,
    target: LlmTarget,
    timeout: int = 60,
    as_of: date | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
    max_results: int = 10,
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Review unique tickers sequentially and combine validated scores without another LLM call."""
    import requests

    if not 1 <= max_results <= 600:
        raise ValueError("The shortlist size must be between 1 and 600.")
    unique: dict[str, Any] = {}
    for document in candidates:
        unique.setdefault(str(document.symbol).strip().upper(), document)
    documents = list(unique.values())
    rows: list[dict[str, str]] = []
    failures: dict[str, str] = {}
    screen_date = as_of or date.today()
    for index, document in enumerate(documents):
        symbol = str(document.symbol).upper()
        if on_progress:
            on_progress(index, len(documents), symbol)
        stop = False
        try:
            result = request_screen_csv(
                [document], target=target, timeout=timeout, as_of=screen_date
            )
            ticker_rows = parse_screen_csv(result)
            validate_screen_rows(ticker_rows, [document], as_of=screen_date)
            rows.extend(ticker_rows)
        except (ValueError, requests.RequestException) as error:
            status = (
                error.response.status_code
                if isinstance(error, requests.HTTPError) and error.response is not None
                else None
            )
            if status in {401, 403}:
                reason = "Model authentication failed"
            elif status == 429:
                reason = "Provider rate limit reached"
            elif isinstance(error, ValueError):
                reason = "Invalid model response"
            else:
                reason = "Model request failed"
            failures[symbol] = reason
            logger.warning("Ticker review failed: %s (%s)", symbol, type(error).__name__)
            stop = status in {401, 403, 429}
            if stop:
                for remaining in documents[index + 1 :]:
                    failures[str(remaining.symbol).upper()] = "Not reviewed: " + reason
        if on_progress:
            on_progress(index + 1, len(documents), symbol)
        if stop:
            break
    rows.sort(key=lambda row: (-float(row["total_score"]), row["ticker"]))
    rows = rows[:max_results]
    for rank, row in enumerate(rows, 1):
        row["rank"] = str(rank)
    validate_screen_rows(rows, documents, as_of=screen_date)
    return rows, failures


@dataclass(frozen=True)
class GrowthScreenSnapshot:
    """Saved run metadata; full result data is loaded only on request."""

    run_id: str
    name: str
    run_at: datetime
    saved_at: datetime


class GrowthScreenSnapshotStore:
    """Persist each user's Growth screen snapshots in their portfolio database."""

    def __init__(self, db_path: Path | None = None) -> None:
        from auth.user_context import resolve_portfolio_db_path
        from db.connection import use_cloud_sql

        self.db_path = Path(db_path or resolve_portfolio_db_path())
        if not use_cloud_sql():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS growth_screen_snapshots (
                      user_id TEXT NOT NULL,
                      run_id TEXT NOT NULL,
                      name TEXT NOT NULL,
                      run_at TEXT NOT NULL,
                      saved_at TEXT NOT NULL,
                      report TEXT NOT NULL,
                      PRIMARY KEY (user_id, run_id)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_growth_screen_snapshots_user_run "
                    "ON growth_screen_snapshots (user_id, run_at DESC)"
                )

    def _connect(self) -> Any:
        from db.connection import open_portfolio_db

        return open_portfolio_db(self.db_path)

    def save(self, report: dict[str, Any], *, name: str) -> GrowthScreenSnapshot:
        from datetime import datetime, timezone

        from db.connection import portfolio_user_id
        from db.parsing import parse_datetime

        run_id = str(report.get("run_id") or "").strip()
        if not run_id or len(run_id) > 100:
            raise ValueError("A valid run ID is required to save a list.")
        if int(report.get("successful_count") or 0) <= 0:
            raise ValueError("At least one model review must complete before saving.")
        if not isinstance(report.get("rows"), list):
            raise ValueError("The screen result is missing its shortlist.")
        run_at = parse_datetime(report.get("run_at") or report.get("snapshot_at")).astimezone(
            timezone.utc
        )
        saved_at = datetime.now(timezone.utc)
        label = name.strip()[:120] or f"Growth {run_at.strftime('%Y-%m-%d %H:%M')} UTC"
        allowed = (
            "run_id",
            "as_of_date",
            "run_at",
            "snapshot_at",
            "constituent_source",
            "constituents_live",
            "symbols",
            "universe_count",
            "library_count",
            "eligible_count",
            "excluded_counts",
            "exclusions",
            "prescreen",
            "shortlist_size",
            "selected_count",
            "attempted_count",
            "successful_count",
            "failures",
            "rows",
            "model_kind",
            "model_name",
            "prompt_fingerprint",
            "prescreen_version",
        )
        payload = {key: report[key] for key in allowed if key in report}
        serialized = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        with self._connect() as conn:
            user_id = conn.user_id or portfolio_user_id()
            json_value = "?::jsonb" if conn.is_postgres else "?"
            conn.execute(
                f"""
                INSERT INTO growth_screen_snapshots
                  (user_id, run_id, name, run_at, saved_at, report)
                VALUES (?, ?, ?, ?, ?, {json_value})
                ON CONFLICT (user_id, run_id) DO NOTHING
                """,
                (user_id, run_id, label, run_at.isoformat(), saved_at.isoformat(), serialized),
            )
            row = conn.execute(
                "SELECT run_id, name, run_at, saved_at FROM growth_screen_snapshots "
                "WHERE user_id = ? AND run_id = ?",
                (user_id, run_id),
            ).fetchone()
        if row is None:
            raise RuntimeError("The Growth list could not be saved.")
        return self._summary(row)

    @staticmethod
    def _summary(row: Any) -> GrowthScreenSnapshot:
        from db.parsing import parse_datetime

        return GrowthScreenSnapshot(
            run_id=str(row["run_id"]),
            name=str(row["name"]),
            run_at=parse_datetime(row["run_at"]).astimezone(timezone.utc),
            saved_at=parse_datetime(row["saved_at"]).astimezone(timezone.utc),
        )

    def list_snapshots(self) -> list[GrowthScreenSnapshot]:
        from db.connection import portfolio_user_id

        with self._connect() as conn:
            user_id = conn.user_id or portfolio_user_id()
            rows = conn.execute(
                "SELECT run_id, name, run_at, saved_at FROM growth_screen_snapshots "
                "WHERE user_id = ? ORDER BY run_at DESC, saved_at DESC, run_id DESC",
                (user_id,),
            ).fetchall()
        return [self._summary(row) for row in rows]

    def load(self, run_id: str) -> dict[str, Any] | None:
        from db.connection import portfolio_user_id

        with self._connect() as conn:
            user_id = conn.user_id or portfolio_user_id()
            row = conn.execute(
                "SELECT report FROM growth_screen_snapshots WHERE user_id = ? AND run_id = ?",
                (user_id, run_id),
            ).fetchone()
        if row is None:
            return None
        payload = row["report"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            raise ValueError("Saved Growth list has an invalid format.")
        return payload


def growth_comparison_baseline(
    snapshots: list[GrowthScreenSnapshot], current: GrowthScreenSnapshot, period: str
) -> GrowthScreenSnapshot | None:
    """Choose the most recent saved run at or before the requested UTC calendar date."""
    import calendar
    from datetime import timedelta

    current_key = (current.run_at, current.saved_at, current.run_id)
    older = [
        item
        for item in snapshots
        if item.run_id != current.run_id and (item.run_at, item.saved_at, item.run_id) < current_key
    ]
    if period == "previous":
        eligible = older
    else:
        day = current.run_at.date()
        if period == "daily":
            cutoff = day - timedelta(days=1)
        elif period == "weekly":
            cutoff = day - timedelta(days=7)
        elif period == "monthly":
            year, month = (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)
            cutoff = date(year, month, min(day.day, calendar.monthrange(year, month)[1]))
        else:
            raise ValueError("Unknown comparison period.")
        eligible = [item for item in older if item.run_at.date() <= cutoff]
    return max(eligible, key=lambda item: (item.run_at, item.saved_at, item.run_id), default=None)


def compare_growth_screen_rows(
    earlier: list[dict[str, Any]], later: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Compare saved shortlist membership, rank, scores and captured prices by ticker."""
    old = {str(row.get("ticker") or "").upper(): row for row in earlier if row.get("ticker")}
    new = {str(row.get("ticker") or "").upper(): row for row in later if row.get("ticker")}
    ordered = sorted(new, key=lambda key: (_num(new[key].get("rank")) or float("inf"), key))
    ordered.extend(sorted(set(old) - set(new)))
    changes: list[dict[str, Any]] = []
    for ticker in ordered:
        previous = old.get(ticker, {})
        current = new.get(ticker, {})
        old_rank, new_rank = _num(previous.get("rank")), _num(current.get("rank"))
        old_score, new_score = _num(previous.get("total_score")), _num(current.get("total_score"))
        old_price, new_price = _num(previous.get("price_usd")), _num(current.get("price_usd"))
        changes.append(
            {
                "ticker": ticker,
                "status": "Retained" if previous and current else "Added" if current else "Removed",
                "earlier_rank": old_rank,
                "later_rank": new_rank,
                "rank_change": old_rank - new_rank
                if old_rank is not None and new_rank is not None
                else None,
                "earlier_score": old_score,
                "later_score": new_score,
                "score_change": round(new_score - old_score, 2)
                if old_score is not None and new_score is not None
                else None,
                "earlier_price_usd": old_price,
                "later_price_usd": new_price,
                "price_change_pct": round((new_price / old_price - 1) * 100, 2)
                if old_price is not None and old_price > 0 and new_price is not None
                else None,
            }
        )
    return changes
