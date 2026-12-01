"""yfinance exception compatibility."""

from types import SimpleNamespace

import pytest
import requests

from utils.yfinance_compat import YFinanceError, yahoo_network_errors


def test_yfinance_error_alias_matches_yfinance_1x() -> None:
    from yfinance.exceptions import YFException

    assert YFinanceError is YFException


def test_yahoo_network_errors_includes_curl_cffi() -> None:
    from curl_cffi.requests.exceptions import RequestException as CurlRequestException

    assert CurlRequestException in yahoo_network_errors()


@pytest.mark.parametrize(
    "error", [TypeError("missing metadata"), requests.ConnectionError("offline")]
)
def test_stock_fetch_returns_unavailable_when_fast_quote_fallback_fails(monkeypatch, error):
    from services.stock_service import StockService

    class OfflineTicker:
        @property
        def info(self):
            raise requests.ConnectionError("offline")

        @property
        def fast_info(self):
            return self

        @property
        def last_price(self):
            raise error

    monkeypatch.setattr("services.stock_service.yf.Ticker", lambda _symbol: OfflineTicker())
    assert StockService.fetch("TST") is None


@pytest.mark.parametrize("metadata", [None, [], "unavailable"])
def test_stock_fetch_rejects_malformed_quote_metadata(monkeypatch, metadata):
    from services.stock_service import StockService

    monkeypatch.setattr(
        "services.stock_service.yf.Ticker", lambda _symbol: SimpleNamespace(info=metadata)
    )
    assert StockService.fetch("TST") is None
