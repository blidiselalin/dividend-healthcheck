"""Tests for S&P 500 universe helpers."""
# ruff: noqa: S101

from __future__ import annotations

from pathlib import Path

import pytest

from data_ingestion.sp500_universe import (
    _FALLBACK_SYMBOLS,
    get_sp500_symbols,
    sectors_match,
    yahoo_ticker,
)


def test_yahoo_ticker_normalizes_dots() -> None:
    assert yahoo_ticker("BRK.B") == "BRK-B"


def test_sectors_match_aliases() -> None:
    assert sectors_match("Health Care", "Healthcare")
    assert sectors_match("Consumer Defensive", "Consumer Staples")
    assert not sectors_match("Energy", "Technology")


def test_get_sp500_symbols_returns_list() -> None:
    symbols = get_sp500_symbols()
    assert len(symbols) >= 400
    assert "AAPL" in symbols
    assert "MSFT" in symbols


def test_bundled_list_not_minimal_fallback() -> None:
    symbols = get_sp500_symbols()
    assert len(symbols) > len(_FALLBACK_SYMBOLS)


def test_load_bundled_sp500_uses_repo_file_when_data_dir_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from data_ingestion import sp500_universe as mod

    monkeypatch.setattr(mod, "DEFAULT_CACHE_PATH", tmp_path / "missing" / "sp500_symbols.json")
    bundled = mod._load_bundled_sp500()
    assert bundled is not None
    assert len(bundled) >= 400


def test_fetch_sp500_constituent_snapshot_refreshes_and_saves_full_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from data_ingestion import sp500_universe as mod

    symbols = [f"T{i:03}" for i in range(503)]
    saved = []
    monkeypatch.setattr(mod, "fetch_sp500_from_wikipedia", lambda: symbols)
    monkeypatch.setattr(mod, "save_cached_symbols", lambda value: saved.append(value))

    snapshot = mod.fetch_sp500_constituent_snapshot()

    assert snapshot["symbols"] == symbols
    assert snapshot["source"] == "Wikipedia"
    assert isinstance(snapshot["source_updated_at"], datetime)
    assert saved == [symbols]


def test_fetch_sp500_constituent_snapshot_uses_only_a_recent_full_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from datetime import datetime

    from data_ingestion import sp500_universe as mod

    cache_path = tmp_path / "sp500_symbols.json"
    symbols = [f"T{i:03}" for i in range(502)]
    updated = datetime.now().isoformat(timespec="seconds")
    cache_path.write_text(
        json.dumps({"updated": updated, "source": "wikipedia", "symbols": symbols}),
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "DEFAULT_CACHE_PATH", cache_path)
    monkeypatch.setattr(
        mod,
        "fetch_sp500_from_wikipedia",
        lambda: (_ for _ in ()).throw(OSError("offline")),
    )

    snapshot = mod.fetch_sp500_constituent_snapshot()
    assert snapshot["symbols"] == symbols
    assert snapshot["source"] == "Recent cache (wikipedia)"


def test_fetch_sp500_constituent_snapshot_rejects_stale_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from datetime import datetime, timedelta

    from data_ingestion import sp500_universe as mod

    cache_path = tmp_path / "sp500_symbols.json"
    cache_path.write_text(
        json.dumps(
            {
                "updated": (datetime.now() - timedelta(days=60)).isoformat(),
                "source": "wikipedia",
                "symbols": [f"T{i:03}" for i in range(502)],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "DEFAULT_CACHE_PATH", cache_path)
    monkeypatch.setattr(
        mod,
        "fetch_sp500_from_wikipedia",
        lambda: (_ for _ in ()).throw(OSError("offline")),
    )

    with pytest.raises(RuntimeError, match="no recent complete cache"):
        mod.fetch_sp500_constituent_snapshot()
