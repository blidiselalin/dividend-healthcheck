"""
Parse Interactive Brokers Activity Statement CSV (AS_Fv2 section format).
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import Enum
from math import isfinite

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_DIVIDEND_SYMBOL_RE = re.compile(r"^([A-Z][A-Z0-9.\-]{0,9})\s*\(")
_DIVIDEND_PER_SHARE_RE = re.compile(
    r"(?:Cash Dividend|Payment in Lieu of Dividend)\s+USD\s+([0-9]+(?:\.[0-9]+)?)"
    r"(?:\s+per Share|\s*\(|$)",
    re.IGNORECASE,
)
_EXECUTION_TIME_RE = re.compile(r"(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_EXECUTION_TIME_RE = re.compile(r"(?<!\d)(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d{1,6})?)?")
_SKIP_SECTION_PREFIXES = ("Total P/L",)
_OPTIONAL_SECTIONS = frozenset(
    {
        "Corporate Actions",
        "Fees",
        "Interest",
        "Stock Yield Enhancement Program Securities Lent",
        "Stock Yield Enhancement Program Collaterals",
        "Forex Balances",
        "Cash Report",
        "Net Stock Position Summary",
        "Codes",
        "Notes",
    }
)
_SKIP_DATA_LABEL_PREFIXES = ("Total", "Starting", "Ending", "SubTotal", "Subtotal")


class ImportIssueLevel(str, Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True)
class ImportIssue:
    level: ImportIssueLevel
    message: str
    section: str | None = None


@dataclass(frozen=True)
class IBKRStatementMeta:
    title: str | None = None
    period: str | None = None
    account: str | None = None
    base_currency: str | None = None
    when_generated: str | None = None
    broker_entity: str | None = None


@dataclass(frozen=True)
class IBKROpenPosition:
    symbol: str
    shares: float
    cost_price: float
    cost_basis: float
    currency: str = "USD"


@dataclass(frozen=True)
class IBKRTrade:
    symbol: str
    trade_date: date
    quantity: float
    price_usd: float
    commission_usd: float
    side: str
    currency: str = "USD"
    raw_row: tuple[str, ...] = field(default_factory=tuple)
    execution_time: str = ""
    execution_id: str = ""
    execution_key: str = ""
    realized_pnl_usd: float | None = None


@dataclass(frozen=True)
class IBKRDividend:
    symbol: str
    pay_date: date
    per_share_usd: float
    gross_usd: float
    currency: str = "USD"
    description: str = ""
    kind: str = "ordinary"
    source_row_number: int = 0
    raw_row: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class IBKRDividendAccrual:
    symbol: str
    ex_date: date
    pay_date: date
    currency: str
    shares: float
    gross: float
    net: float


@dataclass(frozen=True)
class IBKRWithholding:
    symbol: str
    pay_date: date
    amount_usd: float
    currency: str = "USD"
    description: str = ""
    source_row_number: int = 0
    raw_row: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CanonicalIBKRDividend:
    """One posted cash dividend payment ready for idempotent storage."""

    symbol: str
    pay_date: date
    per_share_usd: float
    gross_usd: float
    withholding_usd: float
    net_usd: float
    currency: str
    dividend_type: str
    transaction_status: str
    description: str
    broker_account: str | None
    broker_transaction_id: str | None
    source_row_number: int
    dedup_key: str
    shares_held: float = 0.0


@dataclass(frozen=True)
class IBKRCashTransfer:
    """Incoming or outgoing cash from Deposits & Withdrawals."""

    transfer_date: date
    amount: float
    currency: str
    description: str = ""
    raw_row: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class IBKRMonthlyDeposit:
    """Aggregated deposit totals for one calendar month."""

    year: int
    month: int
    label: str
    deposit_usd: float
    deposit_eur: float
    portfolio_eur: float = 0.0
    native_eur: float = 0.0
    native_usd: float = 0.0


@dataclass
class IBKRActivityStatement:
    meta: IBKRStatementMeta = field(default_factory=IBKRStatementMeta)
    open_positions: list[IBKROpenPosition] = field(default_factory=list)
    trades: list[IBKRTrade] = field(default_factory=list)
    dividends: list[IBKRDividend] = field(default_factory=list)
    withholdings: list[IBKRWithholding] = field(default_factory=list)
    has_dividend_accruals_section: bool = False
    dividend_accruals: list[IBKRDividendAccrual] = field(default_factory=list)
    cash_transfers: list[IBKRCashTransfer] = field(default_factory=list)
    fx_rates: dict[str, float] = field(default_factory=dict)
    nav_total: float | None = None
    deposits_fx_eur_per_usd: float | None = None
    deposits_inflow_total_base: float | None = None
    deposits_inflow_total_all_base: float | None = None
    issues: list[ImportIssue] = field(default_factory=list)
    forex_trades_skipped: int = 0
    internal_transfers_skipped: int = 0
    duplicate_trade_rows: int = 0
    optional_sections_seen: set[str] = field(default_factory=set)
    _source_row_counter: int = 0


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = str(value).strip().strip('"')
    if not text or text in {"--", "-", "N/A"}:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _parse_trade_date(value: str) -> date | None:
    text = str(value).strip().strip('"')
    if not text:
        return None
    for fmt in ("%Y-%m-%d, %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_pay_date(value: str) -> date | None:
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_activity_date(value: str | None) -> date | None:
    """Parse IBKR activity dates across common export formats."""
    if value is None:
        return None
    text = str(value).strip().strip('"')
    if not text:
        return None
    parsed = _parse_trade_date(text) or _parse_pay_date(text)
    if parsed is not None:
        return parsed
    for fmt in (
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%Y/%m/%d",
        "%B %d, %Y",
        "%b %d, %Y",
        "%d-%b-%Y",
        "%d-%b-%y",
    ):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    if " " in text:
        return _parse_activity_date(text.split(" ", 1)[0])
    return None


def normalize_symbol(symbol: str) -> str | None:
    """Normalize a ticker from IBKR CSV rows to portfolio symbol form."""
    sym = symbol.strip().upper()
    if not sym or sym in {"TOTAL", "SUBTOTAL"}:
        return None
    if _SYMBOL_RE.match(sym):
        return sym
    return None


def _normalize_symbol(symbol: str) -> str | None:
    return normalize_symbol(symbol)


def _normalize_currency(value: str) -> str | None:
    currency = value.strip().upper()
    if _CURRENCY_RE.match(currency):
        return currency
    return None


def _header_map(row: list[str]) -> dict[str, int]:
    return {column.strip(): index for index, column in enumerate(row) if column.strip()}


def _cell(
    row: list[str],
    header_map: dict[str, int],
    *names: str,
    fallback_idx: int | None = None,
) -> str | None:
    for name in names:
        index = header_map.get(name)
        if index is not None and index < len(row):
            value = row[index].strip()
            if value:
                return value
    if fallback_idx is not None and fallback_idx < len(row):
        value = row[fallback_idx].strip()
        return value or None
    return None


def _is_internal_transfer(description: str) -> bool:
    lowered = description.strip().lower()
    if not lowered:
        return False
    markers = (
        "internal (transfer",
        "internal transfer",
        "transfer to u",
        "transfer from u",
        "position transfer",
        "portfolio transfer",
        "account transfer",
    )
    return any(marker in lowered for marker in markers)


_DEPOSIT_TOTAL_LABELS = frozenset(
    {
        "Total",
        "Total in EUR",
        "Total in USD",
        "Total Deposits & Withdrawals in EUR",
        "Total Deposits & Withdrawals in USD",
        "Starting Cash",
        "Ending Cash",
        "Starting Balance",
        "Ending Balance",
    }
)


def _is_skip_data_label(label: str) -> bool:
    """True for IBKR total/summary rows that appear as Data rows."""
    text = label.strip()
    if not text:
        return True
    if text in _DEPOSIT_TOTAL_LABELS:
        return True
    if any(text.startswith(prefix) for prefix in _SKIP_DATA_LABEL_PREFIXES):
        return True
    lowered = text.lower()
    return bool("total p/l" in lowered or ("statement period" in lowered and "total" in lowered))


def _is_ignored_section(section: str) -> bool:
    if section in _OPTIONAL_SECTIONS:
        return True
    return any(section.startswith(prefix) for prefix in _SKIP_SECTION_PREFIXES)


def _classify_dividend(description: str, gross: float) -> str:
    lowered = description.lower()
    if "forecast" in lowered or "expected dividend" in lowered:
        return "forecast"
    if "payment in lieu" in lowered:
        return "payment_in_lieu"
    if gross < 0:
        return "reversal"
    if "accrual" in lowered or "(po)" in lowered or "(re)" in lowered:
        return "accrual"
    if "withholding" in lowered or "tax" in lowered:
        return "withholding"
    return "ordinary"


def _raw_row_tuple(row: list[str]) -> tuple[str, ...]:
    return tuple(row)


def _last_numeric_cell(row: list[str], *, start: int = 2) -> float | None:
    for cell in reversed(row[start:]):
        parsed = _parse_float(cell)
        if parsed is not None:
            return parsed
    return None


def _parse_deposits_withdrawals_data_row(
    row: list[str],
    header_map: dict[str, int],
) -> IBKRCashTransfer | None:
    """Parse one Deposits & Withdrawals data row across IBKR column layouts."""
    if len(row) < 5 or row[1].strip() != "Data":
        return None

    row_label = row[2].strip()
    if _is_skip_data_label(row_label):
        return None

    currency = _normalize_currency(
        _cell(row, header_map, "Currency", "CurrencyPrimary", fallback_idx=2)
    )
    date_idx = 3
    desc_idx = 4
    amount_idx = 5

    if currency is None and row_label == "Deposits & Withdrawals" and len(row) >= 7:
        currency = _normalize_currency(row[3])
        date_idx = 4
        desc_idx = 5
        amount_idx = 6
    elif currency is None:
        currency = _normalize_currency(row_label)

    if currency is None:
        return None

    date_text = _cell(
        row,
        header_map,
        "Settle Date",
        "SettleDate",
        "Date",
        "Report Date",
        "Date/Time",
        fallback_idx=date_idx,
    )
    transfer_date = _parse_activity_date(date_text)
    if transfer_date is None and date_idx < len(row):
        transfer_date = _parse_activity_date(row[date_idx])

    description = (_cell(row, header_map, "Description", fallback_idx=desc_idx) or "").strip()
    amount = _parse_float(_cell(row, header_map, "Amount", fallback_idx=amount_idx))
    if amount is None:
        amount = _last_numeric_cell(row, start=date_idx + 1)

    if transfer_date is None or amount is None or amount == 0:
        return None
    if _is_internal_transfer(description) or amount < 0:
        return None

    return IBKRCashTransfer(
        transfer_date=transfer_date,
        amount=amount,
        currency=currency,
        description=description,
        raw_row=_raw_row_tuple(row),
    )


def _monthly_deposit_amounts(
    bucket: dict[str, float],
    *,
    eur_per_usd: float | None,
) -> tuple[float, float]:
    """
    Combine native EUR and USD inflows into paired display totals for one month.

    ``deposit_eur`` is always the month total expressed in EUR. When FX is known,
    ``deposit_usd`` is the same economic amount in USD (not native USD only).
    """
    eur_native = float(bucket.get("EUR", 0.0))
    usd_native = float(bucket.get("USD", 0.0))
    if usd_native > 0 and eur_per_usd:
        deposit_eur = round(eur_native + usd_native * eur_per_usd, 2)
    else:
        deposit_eur = round(eur_native, 2)
    if deposit_eur > 0 and eur_per_usd:
        deposit_usd = round(deposit_eur / eur_per_usd, 2)
    else:
        deposit_usd = round(usd_native, 2)
    return deposit_eur, deposit_usd


def _has_external_usd_deposits(statement: IBKRActivityStatement) -> bool:
    return any(
        transfer.currency == "USD" and not _is_internal_transfer(transfer.description)
        for transfer in statement.cash_transfers
    )


def expected_deposit_inflow_total(statement: IBKRActivityStatement) -> float | None:
    """Statement total to reconcile against — grand total when USD EFT rows are present."""
    if _has_external_usd_deposits(statement) and statement.deposits_inflow_total_all_base:
        return statement.deposits_inflow_total_all_base
    return statement.deposits_inflow_total_base


def sum_deposit_inflows_base(statement: IBKRActivityStatement) -> float:
    """Sum positive deposit inflows converted to the account base currency."""
    base = (statement.meta.base_currency or "USD").strip().upper()
    eur_per_usd = _statement_eur_per_usd(statement)
    month_totals: dict[tuple[int, int], dict[str, float]] = defaultdict(
        lambda: {"USD": 0.0, "EUR": 0.0}
    )
    for transfer in statement.cash_transfers:
        if transfer.amount <= 0:
            continue
        key = (transfer.transfer_date.year, transfer.transfer_date.month)
        month_totals[key][transfer.currency] = (
            month_totals[key].get(transfer.currency, 0.0) + transfer.amount
        )
    total = 0.0
    for bucket in month_totals.values():
        deposit_eur, _ = _monthly_deposit_amounts(bucket, eur_per_usd=eur_per_usd)
        if base == "EUR":
            total += deposit_eur
        elif base == "USD":
            total += bucket.get("USD", 0.0)
            if bucket.get("EUR", 0.0) > 0 and eur_per_usd:
                total += bucket["EUR"] / eur_per_usd
        else:
            total += deposit_eur
    return round(total, 2)


def _reconcile_deposit_parsing(statement: IBKRActivityStatement) -> None:
    for issue in validate_deposit_import(statement):
        statement.issues.append(issue)


def validate_deposit_import(
    statement: IBKRActivityStatement,
    *,
    monthly: list[IBKRMonthlyDeposit] | None = None,
) -> list[ImportIssue]:
    """
    Validate IBKR deposit parsing: statement totals, native splits, and EUR/USD pairs.

    Each month with inflows should have ``deposit_eur ≈ deposit_usd × fx`` when FX is
    available from the statement.
    """
    issues: list[ImportIssue] = []
    if not statement.cash_transfers:
        return issues

    rows = monthly if monthly is not None else build_monthly_deposits(statement)
    eur_per_usd = _statement_eur_per_usd(statement)
    base = (statement.meta.base_currency or "USD").strip().upper()

    for item in rows:
        if item.deposit_eur <= 0.01 and item.deposit_usd <= 0.01:
            continue
        if eur_per_usd and item.deposit_eur > 0.01 and item.deposit_usd > 0.01:
            implied_fx = item.deposit_eur / item.deposit_usd
            tolerance = max(0.02, eur_per_usd * 0.005)
            if abs(implied_fx - eur_per_usd) > tolerance:
                issues.append(
                    ImportIssue(
                        ImportIssueLevel.WARNING,
                        (
                            f"{item.label}: deposit €{item.deposit_eur:,.2f} and "
                            f"${item.deposit_usd:,.2f} imply FX {implied_fx:.4f}, "
                            f"but statement FX is {eur_per_usd:.4f}."
                        ),
                        section="Deposits & Withdrawals",
                    )
                )
        if item.native_eur > 0.01 or item.native_usd > 0.01:
            expected_eur, expected_usd = _monthly_deposit_amounts(
                {"EUR": item.native_eur, "USD": item.native_usd},
                eur_per_usd=eur_per_usd,
            )
            if (
                abs(expected_eur - item.deposit_eur) > 0.05
                or abs(expected_usd - item.deposit_usd) > 0.05
            ):
                issues.append(
                    ImportIssue(
                        ImportIssueLevel.WARNING,
                        (
                            f"{item.label}: parsed totals (€{item.deposit_eur:,.2f}, "
                            f"${item.deposit_usd:,.2f}) do not match native inflows "
                            f"(€{item.native_eur:,.2f}, ${item.native_usd:,.2f})."
                        ),
                        section="Deposits & Withdrawals",
                    )
                )

    expected = expected_deposit_inflow_total(statement)
    if expected is not None and expected > 0:
        parsed_total = sum_deposit_inflows_base(statement)
        tolerance = max(0.05, expected * 0.001)
        difference = abs(parsed_total - expected)
        if difference > tolerance:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING,
                    (
                        f"Parsed deposit inflows ({parsed_total:,.2f} {base}) do not match "
                        f"the statement total ({expected:,.2f} {base}). "
                        f"Review the {difference:,.2f} {base} difference in Deposits & Withdrawals."
                    ),
                    section="Deposits & Withdrawals",
                )
            )

        monthly_total = None
        if base == "EUR":
            monthly_total = round(sum(item.deposit_eur for item in rows if item.deposit_eur > 0), 2)
        elif base == "USD" and eur_per_usd:
            monthly_total = round(sum(item.deposit_usd for item in rows if item.deposit_usd > 0), 2)
        if monthly_total is not None and abs(monthly_total - parsed_total) > tolerance:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING,
                    (
                        f"Monthly deposits total {monthly_total:,.2f} {base} and differ from "
                        f"the parsed inflows of {parsed_total:,.2f} {base}."
                    ),
                    section="Deposits & Withdrawals",
                )
            )

    return issues


def _statement_eur_per_usd(statement: IBKRActivityStatement) -> float | None:
    if statement.deposits_fx_eur_per_usd and statement.deposits_fx_eur_per_usd > 0:
        return statement.deposits_fx_eur_per_usd
    base = (statement.meta.base_currency or "USD").strip().upper()
    if base == "USD":
        eur_rate = statement.fx_rates.get("EUR")
        if eur_rate and eur_rate > 0:
            return eur_rate
    if base == "EUR":
        usd_rate = statement.fx_rates.get("USD")
        if usd_rate and usd_rate > 0:
            return usd_rate
    return None


def _month_label(year: int, month: int) -> str:
    import calendar

    return f"{calendar.month_name[month]} {year}"


def parse_statement_period(period: str) -> tuple[date, date] | None:
    """Parse IBKR Period field, e.g. ``January 1, 2025 - December 31, 2025``."""
    text = str(period or "").strip().strip('"')
    if " - " not in text:
        return None
    start_text, end_text = text.split(" - ", 1)
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            start = datetime.strptime(start_text.strip(), fmt).date()
            end = datetime.strptime(end_text.strip(), fmt).date()
            return start, end
        except ValueError:
            continue
    return None


def statement_deposit_period(statement: IBKRActivityStatement) -> tuple[date, date] | None:
    """Statement month range for deposit sync — Period header or transfer date span."""
    parsed = parse_statement_period(statement.meta.period or "")
    if parsed:
        return parsed
    if not statement.cash_transfers:
        return None
    dates = [transfer.transfer_date for transfer in statement.cash_transfers]
    return min(dates), max(dates)


def _iter_calendar_months(start: date, end: date) -> list[tuple[int, int]]:
    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    end_key = (end.year, end.month)
    while (year, month) <= end_key:
        months.append((year, month))
        month += 1
        if month > 12:
            month = 1
            year += 1
    return months


def _parse_nav_total_row(row: list[str], nav_header_map: dict[str, int]) -> float | None:
    """Extract end-of-statement NAV from a Net Asset Value data row."""
    asset_class = (_cell(row, nav_header_map, "Asset Class", fallback_idx=2) or "").strip()
    if asset_class.lower() != "total":
        return None

    current_total_idx = nav_header_map.get("Current Total")
    if current_total_idx is not None and current_total_idx < len(row):
        nav_value = _parse_float(row[current_total_idx])
        if nav_value is not None:
            return nav_value

    if len(row) >= 5 and _normalize_currency(row[3]):
        nav_value = _parse_float(row[4])
        if nav_value is not None:
            return nav_value

    numerics: list[float] = []
    for cell in row[3:]:
        if _normalize_currency(cell):
            continue
        parsed = _parse_float(cell)
        if parsed is not None:
            numerics.append(parsed)
    if not numerics:
        return None
    if len(numerics) == 1:
        return numerics[0]
    # Headerless IBKR row: Prior, Long, Short, Current Total, Change → use Current Total.
    if len(numerics) >= 4:
        return numerics[-2]
    return numerics[-1]


def _nav_to_portfolio_eur(statement: IBKRActivityStatement) -> float:
    """Convert statement NAV total to EUR for the portfolio snapshot field."""
    if statement.nav_total is None or statement.nav_total <= 0:
        return 0.0
    base = (statement.meta.base_currency or "USD").strip().upper()
    if base == "EUR":
        return round(statement.nav_total, 2)
    if base == "USD":
        eur_rate = statement.fx_rates.get("EUR")
        if eur_rate and eur_rate > 0:
            return round(statement.nav_total * eur_rate, 2)
    return 0.0


def build_monthly_deposits(
    statement: IBKRActivityStatement,
    *,
    include_zero_months: bool = True,
) -> list[IBKRMonthlyDeposit]:
    """
    Aggregate Deposits & Withdrawals rows into monthly_deposits records.

    Multiple inflows in the same calendar month (EUR and/or USD) are summed into
    one row per month. Counts positive cash inflows only (withdrawals are ignored).
    When the statement Period is present, emits every calendar month in that range
    (zero-deposit months included) and assigns NAV to the period's last month.

    Set ``include_zero_months=False`` when merging partial statements so blank
    months from the file period are not written over existing history.
    """
    totals: dict[tuple[int, int], dict[str, float]] = defaultdict(lambda: {"USD": 0.0, "EUR": 0.0})
    for transfer in statement.cash_transfers:
        if transfer.amount <= 0:
            continue
        key = (transfer.transfer_date.year, transfer.transfer_date.month)
        bucket = totals[key]
        bucket[transfer.currency] = bucket.get(transfer.currency, 0.0) + transfer.amount

    period = parse_statement_period(statement.meta.period or "")
    inception_key: tuple[int, int] | None = min(totals) if totals else None
    if period:
        range_start = date(period[0].year, period[0].month, 1)
        if inception_key is not None:
            inception_date = date(inception_key[0], inception_key[1], 1)
            if inception_date > range_start:
                range_start = inception_date
        month_keys = set(_iter_calendar_months(range_start, period[1]))
        month_keys.update(totals)
        month_keys = sorted(month_keys)
    elif totals:
        month_keys = sorted(totals)
    else:
        return []

    nav_eur = _nav_to_portfolio_eur(statement)
    period_end_month: tuple[int, int] | None = None
    if period:
        period_end_month = (period[1].year, period[1].month)
    elif month_keys:
        period_end_month = month_keys[-1]
    rows: list[IBKRMonthlyDeposit] = []
    eur_per_usd = _statement_eur_per_usd(statement)

    for year, month in month_keys:
        bucket = totals.get((year, month), {})
        native_eur = round(float(bucket.get("EUR", 0.0)), 2)
        native_usd = round(float(bucket.get("USD", 0.0)), 2)
        deposit_eur, deposit_usd = _monthly_deposit_amounts(bucket, eur_per_usd=eur_per_usd)
        if not include_zero_months and deposit_eur <= 0.01 and deposit_usd <= 0.01:
            continue
        portfolio_eur = (
            nav_eur
            if period_end_month is not None and (year, month) == period_end_month and nav_eur > 0
            else 0.0
        )
        rows.append(
            IBKRMonthlyDeposit(
                year=year,
                month=month,
                label=_month_label(year, month),
                deposit_usd=deposit_usd,
                deposit_eur=deposit_eur,
                portfolio_eur=portfolio_eur,
                native_eur=native_eur,
                native_usd=native_usd,
            )
        )
    return rows


def deposit_months_with_inflows(monthly: list[IBKRMonthlyDeposit]) -> int:
    """Count months that received a positive deposit inflow."""
    return sum(1 for item in monthly if item.deposit_eur > 0 or item.deposit_usd > 0)


def _statement_activity_years(statement: IBKRActivityStatement) -> set[int]:
    years: set[int] = set()
    for trade in statement.trades:
        years.add(trade.trade_date.year)
    for dividend in statement.dividends:
        years.add(dividend.pay_date.year)
    for transfer in statement.cash_transfers:
        years.add(transfer.transfer_date.year)
    return years


def statement_history_coverage_gaps(statement: IBKRActivityStatement) -> list[ImportIssue]:
    """Report cross-year rows and missing prior-year export hints."""
    issues: list[ImportIssue] = []
    period = parse_statement_period(statement.meta.period or "")
    activity_years = _statement_activity_years(statement)
    if period and activity_years:
        start_year = period[0].year
        if any(year < start_year for year in activity_years):
            issues.append(
                ImportIssue(
                    ImportIssueLevel.INFO,
                    (
                        f"Statement period starts in {start_year} but includes transactions "
                        f"dated {min(activity_years)} — actual dates are preserved."
                    ),
                    section="Statement",
                )
            )
        prior_year = start_year - 1
        if (
            prior_year not in activity_years
            and statement.internal_transfers_skipped > 0
            and start_year >= 2024
        ):
            issues.append(
                ImportIssue(
                    ImportIssueLevel.INFO,
                    (
                        f"No {prior_year} activity in this export and account transfers were "
                        f"detected — import a separate {prior_year} statement if available "
                        f"to avoid portfolio-history gaps."
                    ),
                    section="Transfers",
                )
            )
    return issues


def _parse_trade_order_row(
    row: list[str],
    header_map: dict[str, int],
    statement: IBKRActivityStatement,
) -> None:
    if len(row) < 8 or row[1] != "Data" or row[2] != "Order":
        return
    asset = (_cell(row, header_map, "Asset Category", fallback_idx=3) or row[3]).strip()
    currency = (_cell(row, header_map, "Currency", fallback_idx=4) or row[4]).strip()
    if asset != "Stocks" or currency != "USD":
        if asset == "Forex":
            statement.forex_trades_skipped += 1
        return

    symbol_text = _cell(row, header_map, "Symbol", "Ticker", fallback_idx=5) or row[5]
    symbol = _normalize_symbol(symbol_text)
    date_text = _cell(row, header_map, "Date/Time", "Date", "Trade Date", fallback_idx=6) or row[6]
    trade_date = _parse_trade_date(date_text) or _parse_activity_date(date_text)
    quantity = _parse_float(_cell(row, header_map, "Quantity", fallback_idx=7) or row[7])
    price = _parse_float(
        _cell(row, header_map, "T. Price", "Trade Price", "Price", fallback_idx=8) or row[8]
    )
    commission = _parse_float(
        _cell(row, header_map, "Comm/Fee", "Commission", "Comm", fallback_idx=11)
    )
    code = (_cell(row, header_map, "Code") or "").strip().upper()
    if code in {"TR", "TRANSFER"}:
        statement.internal_transfers_skipped += 1
        return

    if symbol is None or trade_date is None or quantity is None or quantity == 0:
        return
    if price is None or price <= 0:
        statement.issues.append(
            ImportIssue(
                ImportIssueLevel.WARNING,
                f"Skipped trade for {symbol} — invalid price",
                section="Trades",
            )
        )
        return
    side = "buy" if quantity > 0 else "sell"
    realized_pnl = _parse_float(_cell(row, header_map, "Realized P/L", "Realized P&L"))
    if realized_pnl is not None and not isfinite(realized_pnl):
        realized_pnl = None
    report_time = _cell(row, header_map, "Trade Time") or date_text
    time_match = _EXECUTION_TIME_RE.search(report_time)
    execution_id = _cell(
        row, header_map, "IB Execution ID", "IBExecID", "Execution ID", "Trade ID", "TradeID"
    )
    statement.trades.append(
        IBKRTrade(
            symbol=symbol,
            trade_date=trade_date,
            quantity=abs(quantity),
            price_usd=price,
            commission_usd=abs(commission or 0.0),
            side=side,
            currency="USD",
            raw_row=_raw_row_tuple(row),
            execution_time=time.fromisoformat(time_match[0]).isoformat() if time_match else "",
            execution_id=execution_id if execution_id not in {None, "-", "--", "N/A", "0"} else "",
            realized_pnl_usd=realized_pnl if side == "sell" else None,
        )
    )


def _parse_dividend_row(row: list[str], statement: IBKRActivityStatement) -> None:
    if len(row) < 6 or row[1] != "Data":
        return
    currency = row[2].strip()
    if currency not in {"USD", "EUR"}:
        return
    if _is_skip_data_label(currency):
        return
    pay_date = _parse_activity_date(row[3])
    description = row[4].strip()
    gross = _parse_float(row[5])
    if pay_date is None or gross is None or gross == 0:
        return
    sym_match = _DIVIDEND_SYMBOL_RE.match(description)
    if not sym_match:
        statement.issues.append(
            ImportIssue(
                ImportIssueLevel.WARNING,
                f"Could not parse dividend symbol: {description[:60]}",
                section="Dividends",
            )
        )
        return
    symbol = sym_match.group(1)
    per_share_match = _DIVIDEND_PER_SHARE_RE.search(description)
    per_share = float(per_share_match.group(1)) if per_share_match else 0.0
    if per_share <= 0:
        per_share = round(abs(gross), 6)
    statement._source_row_counter += 1
    statement.dividends.append(
        IBKRDividend(
            symbol=symbol,
            pay_date=pay_date,
            per_share_usd=per_share,
            gross_usd=gross,
            currency=currency,
            description=description,
            kind=_classify_dividend(description, gross),
            source_row_number=statement._source_row_counter,
            raw_row=_raw_row_tuple(row),
        )
    )


def _parse_withholding_row(row: list[str], statement: IBKRActivityStatement) -> None:
    if len(row) < 6 or row[1] != "Data":
        return
    currency = row[2].strip()
    if currency not in {"USD", "EUR"}:
        return
    if _is_skip_data_label(currency):
        return
    pay_date = _parse_activity_date(row[3])
    description = row[4].strip()
    amount = _parse_float(row[5])
    if pay_date is None or amount is None or amount == 0:
        return
    sym_match = _DIVIDEND_SYMBOL_RE.match(description)
    if not sym_match:
        return
    symbol = sym_match.group(1)
    statement._source_row_counter += 1
    statement.withholdings.append(
        IBKRWithholding(
            symbol=symbol,
            pay_date=pay_date,
            amount_usd=abs(amount),
            currency=currency,
            description=description,
            source_row_number=statement._source_row_counter,
            raw_row=_raw_row_tuple(row),
        )
    )


def build_canonical_dividends(
    statement: IBKRActivityStatement,
    *,
    eur_per_usd: float | None = None,
    rejected_details: list[dict[str, str]] | None = None,
) -> tuple[list[CanonicalIBKRDividend], int]:
    """
    Normalize IBKR dividend and withholding rows into canonical posted payments.

    Returns canonical rows and a count of rejected raw dividend rows.
    """
    from collections import defaultdict

    from data_ingestion.dividend_transaction import (
        DIVIDEND_TYPE_ACTUAL,
        DIVIDEND_TYPE_PAYMENT_IN_LIEU,
        TRANSACTION_STATUS_POSTED,
        DividendDedupInput,
        build_dedup_key,
        extract_isin,
        net_from_gross_and_withholding,
    )

    withholding_by_key: dict[tuple[str, date], float] = defaultdict(float)
    unavailable_withholding: set[tuple[str, date]] = set()
    for row in statement.withholdings:
        symbol = normalize_symbol(row.symbol) or row.symbol.strip().upper()
        amount = float(row.amount_usd)
        if row.currency == "EUR" and not (eur_per_usd and eur_per_usd > 0):
            unavailable_withholding.add((symbol, row.pay_date))
            continue
        if row.currency == "EUR" and eur_per_usd and eur_per_usd > 0:
            amount = round(amount / eur_per_usd, 2)
        withholding_by_key[(symbol, row.pay_date)] += amount

    account = (statement.meta.account or "").strip() or None
    canonical: list[CanonicalIBKRDividend] = []
    rejected = 0

    exclusion_reasons = {
        "reversal": (
            "Reversal excluded from paid dividend receipts; "
            "compare the correction with your broker statement."
        ),
        "withholding": (
            "Withholding entry excluded as a dividend; "
            "check the statement's withholding tax section."
        ),
        "accrual": "Accrual excluded because it is not a posted dividend payment.",
        "forecast": "Forecast excluded because it is not a posted dividend payment.",
    }
    for dividend in statement.dividends:
        reason = exclusion_reasons.get(dividend.kind)
        if reason is None and dividend.gross_usd <= 0:
            reason = "Non-positive dividend amount excluded; check for a correction or reversal."
        symbol = normalize_symbol(dividend.symbol) or dividend.symbol.strip().upper()
        if (
            reason is None
            and not (eur_per_usd and eur_per_usd > 0)
            and (
                dividend.currency == "EUR" or (symbol, dividend.pay_date) in unavailable_withholding
            )
        ):
            reason = (
                "EUR dividend or withholding requires an EUR/USD exchange rate; import was skipped."
            )
        if reason:
            rejected += 1
            if rejected_details is not None:
                rejected_details.append(
                    {
                        "symbol": dividend.symbol,
                        "date": dividend.pay_date.isoformat(),
                        "reason": reason,
                    }
                )
            continue

        gross_usd = float(dividend.gross_usd)
        per_share_usd = float(dividend.per_share_usd)
        if dividend.currency == "EUR" and eur_per_usd and eur_per_usd > 0:
            gross_usd = round(gross_usd / eur_per_usd, 2)
            if per_share_usd > 0:
                per_share_usd = round(per_share_usd / eur_per_usd, 6)

        withholding_usd = round(withholding_by_key.get((symbol, dividend.pay_date), 0.0), 2)
        net_usd = net_from_gross_and_withholding(
            gross_usd=gross_usd,
            withholding_usd=withholding_usd,
        )
        dividend_type = (
            DIVIDEND_TYPE_PAYMENT_IN_LIEU
            if dividend.kind == "payment_in_lieu"
            else DIVIDEND_TYPE_ACTUAL
        )
        shares_held = round(gross_usd / per_share_usd, 4) if per_share_usd > 0 else 0.0
        dedup_key = build_dedup_key(
            DividendDedupInput(
                broker_account=account,
                broker_transaction_id=None,
                symbol=symbol,
                isin=extract_isin(dividend.description),
                pay_date=dividend.pay_date,
                currency="USD",
                gross_usd=gross_usd,
                withholding_usd=withholding_usd,
                net_usd=net_usd,
            )
        )
        canonical.append(
            CanonicalIBKRDividend(
                symbol=symbol,
                pay_date=dividend.pay_date,
                per_share_usd=per_share_usd,
                gross_usd=gross_usd,
                withholding_usd=withholding_usd,
                net_usd=net_usd,
                currency="USD",
                dividend_type=dividend_type,
                transaction_status=TRANSACTION_STATUS_POSTED,
                description=dividend.description,
                broker_account=account,
                broker_transaction_id=None,
                source_row_number=dividend.source_row_number,
                dedup_key=dedup_key,
                shares_held=shares_held,
            )
        )

    return canonical, rejected


def _parse_dividend_accrual(row: list[str], columns: dict[str, int]) -> IBKRDividendAccrual | None:
    if _cell(row, columns, "Asset Category") != "Stocks":
        return None
    symbol = _normalize_symbol(_cell(row, columns, "Symbol") or "")
    ex_date = _parse_activity_date(_cell(row, columns, "Ex Date"))
    pay_date = _parse_activity_date(_cell(row, columns, "Pay Date"))
    currency = _cell(row, columns, "Currency") or ""
    gross = _parse_float(_cell(row, columns, "Gross Amount"))
    net = _parse_float(_cell(row, columns, "Net Amount"))
    shares = _parse_float(_cell(row, columns, "Quantity"))
    if not symbol or ex_date is None or pay_date is None or pay_date < ex_date:
        return None
    if gross is None or net is None or shares is None:
        return None
    if not all(isfinite(value) for value in (gross, net, shares)) or not gross or not shares:
        return None
    return IBKRDividendAccrual(
        symbol, ex_date, pay_date, currency, abs(shares) if gross > 0 else -abs(shares), gross, net
    )


def _parse_transfer_row(row: list[str], statement: IBKRActivityStatement) -> None:
    """Account/stock migration rows — counted but not imported as trades or deposits."""
    if len(row) < 4 or row[1] != "Data":
        return
    description = " ".join(cell.strip() for cell in row[3:] if cell.strip())
    if _is_internal_transfer(description) or "transfer" in description.lower():
        statement.internal_transfers_skipped += 1


def parse_activity_statement_csv(content: str | bytes) -> IBKRActivityStatement:  # noqa: C901
    """Parse IBKR Activity Statement CSV text into structured sections."""
    if isinstance(content, bytes):
        text = content.decode("utf-8-sig", errors="replace")
    else:
        text = content.lstrip("\ufeff")

    reader = csv.reader(io.StringIO(text))
    statement = IBKRActivityStatement()
    deposits_header_map: dict[str, int] = {}
    trades_header_map: dict[str, int] = {}
    nav_header_map: dict[str, int] = {}
    accrual_header_map: dict[str, int] = {}
    deposits_subsection: str | None = None
    deposits_usd_gross: float | None = None

    for row in reader:
        if not row:
            continue
        section = row[0].strip()
        if section == "Change in Dividend Accruals" and len(row) >= 2:
            if row[1] == "Header":
                accrual_header_map = _header_map(row)
                statement.has_dividend_accruals_section = True
            elif row[1] == "Data":
                accrual = _parse_dividend_accrual(row, accrual_header_map)
                if accrual is not None:
                    statement.dividend_accruals.append(accrual)
            continue
        if _is_ignored_section(section):
            statement.optional_sections_seen.add(section)
            continue
        if section.startswith("Total P/L"):
            continue
        if section == "Statement" and len(row) >= 4 and row[1] == "Data":
            key = row[2].strip()
            value = row[3].strip()
            if key == "Title":
                statement.meta = IBKRStatementMeta(
                    title=value,
                    period=statement.meta.period,
                    account=statement.meta.account,
                    base_currency=statement.meta.base_currency,
                    when_generated=statement.meta.when_generated,
                    broker_entity=statement.meta.broker_entity,
                )
            elif key == "Period":
                statement.meta = IBKRStatementMeta(
                    title=statement.meta.title,
                    period=value,
                    account=statement.meta.account,
                    base_currency=statement.meta.base_currency,
                    when_generated=statement.meta.when_generated,
                    broker_entity=statement.meta.broker_entity,
                )
            elif key == "WhenGenerated":
                statement.meta = IBKRStatementMeta(
                    title=statement.meta.title,
                    period=statement.meta.period,
                    account=statement.meta.account,
                    base_currency=statement.meta.base_currency,
                    when_generated=value,
                    broker_entity=statement.meta.broker_entity,
                )
        elif section == "Account Information" and len(row) >= 4 and row[1] == "Data":
            field = row[2].strip()
            value = row[3].strip()
            if field == "Account":
                statement.meta = IBKRStatementMeta(
                    title=statement.meta.title,
                    period=statement.meta.period,
                    account=value,
                    base_currency=statement.meta.base_currency,
                    when_generated=statement.meta.when_generated,
                    broker_entity=statement.meta.broker_entity,
                )
            elif field == "Base Currency":
                statement.meta = IBKRStatementMeta(
                    title=statement.meta.title,
                    period=statement.meta.period,
                    account=statement.meta.account,
                    base_currency=value,
                    when_generated=statement.meta.when_generated,
                    broker_entity=statement.meta.broker_entity,
                )
            elif field in {"Broker", "Legal Entity", "Company", "Brokerage"}:
                statement.meta = IBKRStatementMeta(
                    title=statement.meta.title,
                    period=statement.meta.period,
                    account=statement.meta.account,
                    base_currency=statement.meta.base_currency,
                    when_generated=statement.meta.when_generated,
                    broker_entity=value,
                )
        elif section == "Open Positions" and row[1:4] == ["Data", "Summary", "Stocks"]:
            currency = row[4].strip() if len(row) > 4 else ""
            if currency and currency != "USD":
                continue
            symbol = _normalize_symbol(row[5]) if len(row) > 5 else None
            shares = _parse_float(row[6]) if len(row) > 6 else None
            if (
                not currency
                or symbol is None
                or shares is None
                or not isfinite(shares)
                or shares < 0
            ):
                statement.issues.append(
                    ImportIssue(
                        ImportIssueLevel.WARNING,
                        f"Invalid or unsupported position row for {symbol or 'unknown symbol'}.",
                        section="Open Positions",
                    )
                )
                continue
            if shares == 0:
                continue
            cost_price = _parse_float(row[8]) if len(row) > 8 else None
            cost_basis = _parse_float(row[9]) if len(row) > 9 else None
            if (
                cost_price is None
                or not isfinite(cost_price)
                or cost_price < 0
                or cost_basis is None
                or not isfinite(cost_basis)
                or cost_basis < 0
            ):
                statement.issues.append(
                    ImportIssue(
                        ImportIssueLevel.WARNING,
                        f"Open position {symbol} has missing or invalid cost fields",
                        section="Open Positions",
                    )
                )
                continue
            statement.open_positions.append(
                IBKROpenPosition(
                    symbol=symbol,
                    shares=shares,
                    cost_price=cost_price,
                    cost_basis=cost_basis,
                    currency=currency,
                )
            )
        elif section == "Trades" and len(row) >= 4:
            if row[1] == "Header":
                trades_header_map = _header_map(row)
                continue
            if row[1] == "Data":
                _parse_trade_order_row(row, trades_header_map, statement)
        elif section == "Dividends" and len(row) >= 4:
            _parse_dividend_row(row, statement)
        elif section in {"Withholding Tax", "Withholding"} and len(row) >= 4:
            _parse_withholding_row(row, statement)
        elif section == "Transfers" and len(row) >= 4:
            _parse_transfer_row(row, statement)
        elif section == "Deposits & Withdrawals" and len(row) >= 4:
            if row[1] == "Header":
                deposits_header_map = _header_map(row)
                deposits_subsection = None
                continue
            if row[1] != "Data":
                continue

            row_label = row[2].strip()
            if _is_skip_data_label(row_label):
                total_amount = None
                if row_label == "Total in EUR":
                    total_amount = _parse_float(
                        _cell(row, deposits_header_map, "Amount", fallback_idx=5)
                    )
                    if total_amount and deposits_usd_gross and deposits_usd_gross > 0:
                        statement.deposits_fx_eur_per_usd = round(
                            total_amount / deposits_usd_gross,
                            8,
                        )
                elif row_label in _DEPOSIT_TOTAL_LABELS or row_label.startswith("Total "):
                    total_amount = _parse_float(
                        _cell(row, deposits_header_map, "Amount", fallback_idx=5)
                    )
                    if total_amount is None:
                        total_amount = _last_numeric_cell(row, start=3)
                    base = (statement.meta.base_currency or "USD").strip().upper()
                    if row_label == "Total" and deposits_subsection == "USD" and total_amount:
                        deposits_usd_gross = total_amount
                    if (
                        total_amount
                        and total_amount > 0
                        and row_label == "Total"
                        and deposits_subsection == base
                    ):
                        statement.deposits_inflow_total_base = total_amount
                    if (
                        total_amount
                        and total_amount > 0
                        and row_label == "Total Deposits & Withdrawals in EUR"
                    ) or (
                        total_amount
                        and total_amount > 0
                        and row_label == "Total Deposits & Withdrawals in USD"
                    ):
                        statement.deposits_inflow_total_all_base = total_amount
                continue

            transfer = _parse_deposits_withdrawals_data_row(row, deposits_header_map)
            row_currency = _normalize_currency(
                _cell(row, deposits_header_map, "Currency", "CurrencyPrimary", fallback_idx=2)
            )
            if row_currency is None and row[2].strip() not in _DEPOSIT_TOTAL_LABELS:
                row_currency = _normalize_currency(row[2].strip())
            if row_currency is not None:
                deposits_subsection = row_currency
            if transfer is None:
                continue
            statement.cash_transfers.append(transfer)
        elif section == "Base Currency Exchange Rate" and len(row) >= 4 and row[1] == "Data":
            currency = _normalize_currency(row[2])
            rate = _parse_float(row[3])
            if currency and rate and rate > 0:
                statement.fx_rates[currency] = rate
        elif section == "Net Asset Value" and len(row) >= 4:
            if row[1] == "Header":
                nav_header_map = _header_map(row)
                continue
            if row[1] != "Data":
                continue
            asset_class = (_cell(row, nav_header_map, "Asset Class", fallback_idx=2) or "").strip()
            if asset_class.lower() != "total":
                continue
            nav_value = _parse_nav_total_row(row, nav_header_map)
            if nav_value is not None:
                statement.nav_total = nav_value

    _reconcile_deposit_parsing(statement)
    return statement


def statement_has_importable_data(statement: IBKRActivityStatement) -> bool:
    """True when the statement contains holdings, activity, or cash flows to import."""
    return bool(
        statement.open_positions
        or statement.trades
        or statement.dividends
        or statement.cash_transfers
    )


def validate_statement(statement: IBKRActivityStatement) -> list[ImportIssue]:
    """Return validation issues; fatal errors block import."""
    issues = list(statement.issues)
    issues.extend(statement_history_coverage_gaps(statement))
    title_ok = statement.meta.title and "activity statement" in statement.meta.title.lower()
    if not title_ok and not statement_has_importable_data(statement):
        issues.append(
            ImportIssue(
                ImportIssueLevel.ERROR,
                "File does not look like an IBKR Activity Statement.",
            )
        )
    if not statement.open_positions:
        if statement_has_importable_data(statement):
            issues.append(
                ImportIssue(
                    ImportIssueLevel.WARNING,
                    "No open stock positions could be parsed. Merge keeps existing holdings "
                    "and imports trades, dividends, and deposits. Include Open Positions "
                    "in the statement to update holdings.",
                )
            )
        else:
            issues.append(
                ImportIssue(
                    ImportIssueLevel.ERROR,
                    "No importable portfolio data found in statement.",
                )
            )
    symbols = [pos.symbol for pos in statement.open_positions]
    if symbols and len(symbols) != len(set(symbols)):
        issues.append(
            ImportIssue(
                ImportIssueLevel.ERROR,
                "Duplicate symbols in Open Positions section.",
            )
        )
    if not statement.trades:
        issues.append(
            ImportIssue(
                ImportIssueLevel.WARNING,
                "No stock trades in statement period — holdings will still import.",
            )
        )
    if not statement.dividends:
        issues.append(
            ImportIssue(
                ImportIssueLevel.WARNING,
                "No cash dividends in statement period.",
            )
        )
    if not statement.cash_transfers:
        issues.append(
            ImportIssue(
                ImportIssueLevel.WARNING,
                "No deposits or withdrawals in statement period.",
            )
        )
    return issues


def has_blocking_errors(issues: list[ImportIssue]) -> bool:
    return any(issue.level == ImportIssueLevel.ERROR for issue in issues)


def statement_symbol_scope(statement: IBKRActivityStatement) -> set[str]:
    """Symbols touched by open positions, trades, or dividends in the statement."""
    symbols = {pos.symbol for pos in statement.open_positions}
    symbols.update(trade.symbol for trade in statement.trades)
    symbols.update(dividend.symbol for dividend in statement.dividends)
    return symbols
