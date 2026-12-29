"""
Stock statistics with shared-library evidence and an API fallback.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from models.stock import DividendHistory, StockData
from services.shared_market_db import get_document
from services.stock_service import StockService
from utils.converters import document_to_stock_data
from utils.yfinance_compat import yahoo_network_errors


class EnhancedStockService:
    """Load complete portfolio statistics from the market library or the API."""

    def __init__(self, staleness_days: int = 7) -> None:
        self._staleness_threshold = timedelta(days=staleness_days)

    def fetch(self, symbol: str) -> StockData | None:
        """Use a fresh library record or merge available history into the API result."""
        symbol = symbol.upper().strip()

        document = get_document(symbol)
        db_data = document_to_stock_data(document) if document is not None else None
        if db_data and self._is_data_complete(db_data) and self._is_data_fresh(db_data):
            return db_data

        try:
            api_data = StockService.fetch(symbol)
        except yahoo_network_errors():
            api_data = None

        if api_data:
            api_data.data_sources = ["Public API"]
            return self._enhance_with_db_data(api_data, db_data) if db_data else api_data

        if db_data:
            db_data.data_sources = ["Vector DB (incomplete)"]
        return db_data

    def _is_data_complete(self, data: StockData) -> bool:
        """
        Check if stock data has the essential fields populated.

        Essential fields for dividend analysis:
        - Price
        - Dividend yield or dividend rate
        - Either PE ratio or payout ratio
        """
        # Must have price
        has_price = data.price is not None and data.price > 0

        # Must have dividend info
        has_dividend = (data.dividend_yield_pct is not None and data.dividend_yield_pct > 0) or (
            data.dividend_rate is not None and data.dividend_rate > 0
        )

        # Should have some valuation metric
        has_valuation = (
            (data.trailing_pe is not None and data.trailing_pe > 0)
            or (data.forward_pe is not None and data.forward_pe > 0)
            or (data.payout_ratio_pct is not None and data.payout_ratio_pct > 0)
        )

        # Data quality check (if score exists and is high enough)
        quality_ok = data.data_quality_score is None or data.data_quality_score >= 50

        return has_price and has_dividend and (has_valuation or quality_ok)

    def _enhance_with_db_data(self, api_data: StockData, db_data: StockData) -> StockData:
        """Enhance API data with useful fields from DB data."""
        # Add dividend streak if DB has better data
        if db_data.dividend_history and db_data.dividend_history.consecutive_years:
            if not api_data.dividend_history or api_data.dividend_history.consecutive_years == 0:
                api_data.dividend_history = db_data.dividend_history
            elif (
                db_data.dividend_history.consecutive_years
                > api_data.dividend_history.consecutive_years
            ):
                api_data.dividend_history = DividendHistory(
                    consecutive_years=db_data.dividend_history.consecutive_years,
                    total_years=api_data.dividend_history.total_years,
                    cagr_5y=api_data.dividend_history.cagr_5y or db_data.dividend_history.cagr_5y,
                    cagr_10y=api_data.dividend_history.cagr_10y
                    or db_data.dividend_history.cagr_10y,
                    current_annual=api_data.dividend_history.current_annual,
                    ex_dividend_date=api_data.dividend_history.ex_dividend_date,
                )

        # Track sources
        api_data.data_sources = ["Public API", "Enhanced: Vector DB"]

        return api_data

    def _is_data_fresh(self, data: StockData) -> bool:
        """Check if stock data is fresh enough."""
        # If no timestamp info, assume it's fresh
        if not hasattr(data, "_last_updated") or data._last_updated is None:
            return True

        age = datetime.now() - data._last_updated
        return age < self._staleness_threshold
