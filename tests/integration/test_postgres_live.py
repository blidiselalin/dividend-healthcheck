"""Live PostgreSQL integration tests (run in CI with a Postgres service)."""
# ruff: noqa: S101

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("reset_db_connection_state"),
]


def test_schema_and_market_document_roundtrip(pg_user_id: str) -> None:
    from data_ingestion.models import StockDocument
    from db.connection import ensure_schema, get_connection, use_cloud_sql
    from db.postgres_market_store import PostgresMarketStore
    from services.stock_analysis_service import load_independent_stock_analysis

    assert use_cloud_sql()
    ensure_schema()

    doc = StockDocument(symbol="INTC", name="Intel Corp", sector="Technology")
    doc.in_portfolio = True
    doc.portfolio_shares = 10
    store = PostgresMarketStore()
    store.add_documents([doc])

    with get_connection() as connection:
        row = connection.execute(
            "SELECT document FROM stock_documents WHERE symbol = %s", ("INTC",)
        ).fetchone()
        versions = {
            item["version"]
            for item in connection.execute("SELECT version FROM schema_migrations").fetchall()
        }
        column = connection.execute(
            """
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'purchase_journal' AND column_name = 'broker_fills_json'
            """
        ).fetchone()
        table = connection.execute(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_name = 'growth_screen_snapshots'
            """
        ).fetchone()
    assert "in_portfolio" not in row["document"]
    assert "portfolio_shares" not in row["document"]
    assert {
        "013_remove_shared_portfolio_fields",
        "014_growth_screen_snapshots",
        "015_purchase_journal_broker_fills",
    } <= versions
    assert column is not None
    assert table is not None

    loaded = store.get_by_symbol("INTC")
    assert loaded is not None
    assert loaded.name == "Intel Corp"
    assert store.count() >= 1

    analysis = load_independent_stock_analysis(
        "INTC", include_yield_channel=False, library_only=True
    )
    assert analysis is not None
    assert analysis.stock_data.name == "Intel Corp"
    assert analysis.history_summary["library_hit"] is True

    store.delete_symbols(["INTC"])


def test_sp500_constituent_snapshot_roundtrip() -> None:
    from db.connection import ensure_schema, get_connection
    from db.postgres_market_history_store import PostgresMarketHistoryStore

    ensure_schema()
    store = PostgresMarketHistoryStore()
    symbols = [f"ZX{i:03}" for i in range(500)]
    snapshot = store.record_sp500_constituent_snapshot(
        symbols,
        source="integration fixture",
        source_updated_at=datetime.now(timezone.utc),
    )
    try:
        store.update_sp500_history_status(
            snapshot["membership_hash"],
            status="complete",
            summary={"price_history_ready": 500},
        )
        rows = store.list_sp500_constituent_snapshots(limit=1)
        assert rows[0]["snapshot_id"] == snapshot["snapshot_id"]
        assert rows[0]["symbols"] == symbols
        assert rows[0]["history_status"] == "complete"
        assert rows[0]["history_summary"] == {"price_history_ready": 500}
    finally:
        with get_connection() as conn:
            conn.execute(
                "DELETE FROM sp500_constituent_snapshots WHERE snapshot_id = %s",
                (snapshot["snapshot_id"],),
            )


def test_portfolio_holdings_roundtrip(pg_user_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from data_ingestion.portfolio_store import PortfolioStore
    from db.connection import ensure_schema

    ensure_schema()
    monkeypatch.setattr("db.connection.portfolio_user_id", lambda: pg_user_id)

    store = PortfolioStore(seed=False)
    store.upsert_holding("KO", shares=10, avg_cost_per_share=55.0, company_name="Coca-Cola")

    holdings = store.list_holdings()
    assert len(holdings) == 1
    assert holdings[0].symbol == "KO"
    assert holdings[0].shares == 10

    store.delete_holding("KO")
    assert store.list_holdings() == []


def test_user_store_upsert_and_admin_preserve(pg_user_id: str) -> None:
    from auth.user_store import UserStore
    from db.connection import ensure_schema

    ensure_schema()
    store = UserStore()

    user = store.upsert_from_login(
        user_id=pg_user_id,
        email=f"{pg_user_id}@example.com",
        name="Integration User",
        picture_url=None,
        is_admin=True,
    )
    assert user.is_admin is True

    again = store.upsert_from_login(
        user_id=pg_user_id,
        email=f"{pg_user_id}@example.com",
        name="Integration User",
        picture_url=None,
        is_admin=False,
    )
    assert again.is_admin is True


def test_login_id_change_carries_owned_portfolio_and_research(pg_user_id: str) -> None:
    from auth.user_context import bind_background_user_id
    from auth.user_store import UserStore
    from services.portfolio_context import create_portfolio_context
    from services.research_screen import GrowthScreenSnapshotStore

    users = UserStore()
    email = f"{pg_user_id}@example.com"
    users.upsert_from_login(user_id=pg_user_id, email=email, name="Local", picture_url=None)
    users.set_sector_targets(pg_user_id, {"Consumer Staples": 100.0})
    with bind_background_user_id(pg_user_id):
        ctx = create_portfolio_context()
        ctx.portfolio.upsert_holding("KO", shares=5, avg_cost_per_share=50.0)
        ctx.journal.add_purchase("KO", date(2025, 1, 5), 50.0, shares=5)
        ctx.deposits.upsert_deposit(
            year=2025,
            month=1,
            label="Jan 2025",
            deposit_eur=250.0,
            deposit_usd=275.0,
            portfolio_eur=250.0,
        )
        ctx.dividends.upsert_monthly_total(2025, 2, gross_usd=2.5, net_usd=2.25)
        ctx.receipts.upsert_broker_receipt(
            symbol="KO",
            ex_date=date(2025, 2, 1),
            pay_date=date(2025, 2, 15),
            per_share_usd=0.5,
            shares_held=5,
            gross_usd=2.5,
            withholding_usd=0.25,
            net_usd=2.25,
            dedup_key="ko-2025-02-15",
        )
        ctx.receipts.save_broker_dividend_schedule(
            account="TEST-ACCOUNT",
            period_start=date(2025, 2, 1),
            period_end=date(2025, 2, 28),
            payments=[],
            updated_events=set(),
        )
        GrowthScreenSnapshotStore().save(
            {
                "run_id": "rekeyed-growth-list",
                "run_at": datetime.now(timezone.utc).isoformat(),
                "successful_count": 1,
                "rows": [{"ticker": "KO"}],
            },
            name="Growth list",
        )

    canonical_id = f"{pg_user_id}-canonical"
    user = users.upsert_from_login(
        user_id=canonical_id, email=email, name="Signed in", picture_url=None
    )
    assert user.id == canonical_id
    assert users.get_by_id(pg_user_id) is None
    assert users.get_sector_targets(canonical_id)["Consumer Staples"] == 100.0
    with bind_background_user_id(canonical_id):
        ctx = create_portfolio_context()
        assert ctx.portfolio.list_holdings()[0].symbol == "KO"
        assert ctx.journal.list_purchases()[0].symbol == "KO"
        assert ctx.deposits.list_deposits()[0].deposit_usd == 275.0
        assert ctx.dividends.list_dividends()[0].net_usd == 2.25
        assert ctx.receipts.list_for_symbol("KO")[0].net_usd == 2.25
        schedule = ctx.receipts.list_broker_dividend_schedules()[0]
        assert schedule.period_start == date(2025, 2, 1)
        assert schedule.period_end == date(2025, 2, 28)
        saved = GrowthScreenSnapshotStore().load("rekeyed-growth-list")
        assert saved is not None and saved["rows"] == [{"ticker": "KO"}]


def test_dividend_and_deposit_stores(pg_user_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from data_ingestion.deposits_store import DepositsStore
    from data_ingestion.dividend_income_store import DividendIncomeStore
    from db.connection import ensure_schema

    ensure_schema()
    monkeypatch.setattr("db.connection.portfolio_user_id", lambda: pg_user_id)

    deposits = DepositsStore(seed=False)
    dep = deposits.upsert_deposit(
        year=2025,
        month=5,
        label="May 2025",
        deposit_eur=100.0,
        deposit_usd=110.0,
        portfolio_eur=5000.0,
    )
    assert dep.period_key == "2025-05"
    assert len(deposits.list_deposits()) == 1

    dividends = DividendIncomeStore(seed=False)
    with dividends._connect() as conn:
        conn.execute(
            """
            INSERT INTO net_dividends (user_id, period_key, year, month, net_usd)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id, period_key) DO UPDATE SET net_usd = excluded.net_usd
            """,
            (conn.user_id, "2025-05", 2025, 5, 42.50),
        )
    listed = dividends.list_dividends()
    assert len(listed) == 1
    assert listed[0].net_usd == pytest.approx(42.50)


def test_migrate_script_users_and_portfolio(tmp_path: Path, pg_user_id: str) -> None:
    import sqlite3

    from db.connection import ensure_schema, get_connection, use_cloud_sql
    from scripts.migrate_to_cloud_sql import _import_portfolio_db, _import_users

    assert use_cloud_sql()
    ensure_schema()

    users_db = tmp_path / "users.db"
    with sqlite3.connect(users_db) as conn:
        conn.execute(
            """
            CREATE TABLE users (
              id TEXT PRIMARY KEY, email TEXT NOT NULL, name TEXT, picture_url TEXT,
              created_at TEXT NOT NULL, last_login_at TEXT NOT NULL,
              is_active INTEGER NOT NULL, is_admin INTEGER NOT NULL
            )
            """
        )
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO users VALUES (?,?,?,?,?,?,?,?)",
            (pg_user_id, f"{pg_user_id}@example.com", "Migrator", None, now, now, 1, 0),
        )

    portfolio_db = tmp_path / "users" / pg_user_id / "portfolio.db"
    portfolio_db.parent.mkdir(parents=True)
    with sqlite3.connect(portfolio_db) as conn:
        conn.execute(
            """
            CREATE TABLE holdings (
              symbol TEXT PRIMARY KEY, shares REAL, avg_cost_per_share REAL,
              acquisition_value REAL, commission REAL, dividends_paid REAL,
              estimated_avg_price REAL, sort_order INTEGER, company_name TEXT
            )
            """
        )
        conn.execute("INSERT INTO holdings VALUES ('PEP', 5, 150, 750, 0, 0, 150, 1, 'PepsiCo')")

    assert _import_users(tmp_path) == 1
    stats = _import_portfolio_db(portfolio_db, pg_user_id, data_dir=tmp_path)
    assert stats["holdings"] == 1

    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS count FROM holdings WHERE user_id = %s",
            (pg_user_id,),
        ).fetchone()
    assert int(row["count"]) == 1


def test_db_admin_validate_and_query(pg_user_id: str) -> None:
    from datetime import date

    from data_ingestion.models import DividendRecord, PriceHistory, StockDocument
    from db.connection import ensure_schema, get_connection, use_cloud_sql
    from db.postgres_market_store import PostgresMarketStore
    from services.db_admin_service import (
        inspect_stock_symbol,
        run_readonly_query,
        validate_all_tables,
    )

    assert use_cloud_sql()
    ensure_schema()

    doc = StockDocument(symbol="ADMINT", name="Admin Test", sector="Technology")
    doc.price_history = [
        PriceHistory(
            date=date(2020, 1, 2),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1_000_000,
        )
    ] * 300
    doc.dividend_history = [
        DividendRecord(
            ex_date=date(2020, m, 1),
            payment_date=date(2020, m, 15),
            amount=0.5,
        )
        for m in range(1, 5)
    ]
    store = PostgresMarketStore()
    store.add_documents([doc])

    checks = validate_all_tables()
    stock = next(c for c in checks if c.name == "stock_documents")
    assert stock.row_count >= 1

    probe = inspect_stock_symbol("ADMINT")
    assert probe["ok"] is True
    assert probe["price_points"] == 300
    assert probe["dividend_payments"] == 4

    result = run_readonly_query("SELECT symbol FROM stock_documents WHERE symbol = 'ADMINT'")
    assert result.ok is True
    assert result.rows[0]["symbol"] == "ADMINT"

    with get_connection() as conn:
        conn.execute("DELETE FROM stock_documents WHERE symbol = %s", ("ADMINT",))


def test_history_tables_populated_on_add_documents() -> None:
    """Migration 003 tables receive rows when documents are written."""
    from data_ingestion.models import DividendRecord, PriceHistory, StockDocument
    from db.connection import ensure_schema, get_connection, use_cloud_sql
    from db.postgres_market_store import PostgresMarketStore

    assert use_cloud_sql()
    ensure_schema()

    doc = StockDocument(symbol="HISTT", name="History Table Test")
    doc.price_history = [
        PriceHistory(
            date=date(2024, 1, d),
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1000,
        )
        for d in range(1, 11)
    ]
    doc.dividend_history = [
        DividendRecord(ex_date=date(2024, m, 1), payment_date=date(2024, m, 15), amount=0.5)
        for m in range(1, 5)
    ]

    PostgresMarketStore().add_documents([doc])

    with get_connection() as conn:
        price_count = conn.execute(
            "SELECT COUNT(*) AS n FROM stock_price_history WHERE symbol = 'HISTT'"
        ).fetchone()["n"]
        div_count = conn.execute(
            "SELECT COUNT(*) AS n FROM stock_dividend_history WHERE symbol = 'HISTT'"
        ).fetchone()["n"]

    assert price_count == 10
    assert div_count == 4

    loaded = PostgresMarketStore().get_by_symbol("HISTT")
    assert loaded is not None
    assert len(loaded.price_history) == 10
    assert len(loaded.dividend_history) == 4

    PostgresMarketStore().delete_symbols(["HISTT"])


def test_market_library_migration_from_fallback_json(tmp_path: Path) -> None:
    from data_ingestion.models import StockDocument
    from db.connection import ensure_schema, use_cloud_sql
    from scripts.migrate_to_cloud_sql import _import_market_library

    assert use_cloud_sql()
    ensure_schema()

    vdb = tmp_path / "vectordb"
    vdb.mkdir()
    doc = StockDocument(symbol="MIG", name="Migrate Test")
    (vdb / "fallback_store.json").write_text(json.dumps({doc.document_id: doc.to_full_dict()}))

    imported = _import_market_library(tmp_path)
    assert imported == 1

    from db.postgres_market_store import PostgresMarketStore

    assert PostgresMarketStore().get_by_symbol("MIG") is not None
    PostgresMarketStore().delete_symbols(["MIG"])


def test_broker_import_keeps_two_portfolios_isolated(
    pg_user_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pandas as pd

    from auth.user_context import bind_background_user_id
    from db.connection import get_connection
    from services.portfolio_broker_import_service import ImportMode, apply_import
    from services.portfolio_context import create_portfolio_context

    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history", lambda *a, **kw: pd.DataFrame()
    )
    monkeypatch.setattr("data_ingestion.providers.stooq.StooqProvider.fetch", lambda *_: None)
    sample = (
        Path(__file__).resolve().parents[1] / "fixtures" / "ibkr_activity_sample.csv"
    ).read_text(encoding="utf-8")

    with bind_background_user_id(pg_user_id):
        first = apply_import(sample, mode=ImportMode.REPLACE)
        journal_before = create_portfolio_context().journal.list_purchases(portfolio_only=False)
        assert first.holdings_upserted == 2
        assert first.trades_imported == 3
        assert first.dividends_imported == 2

    with bind_background_user_id(f"{pg_user_id}-other"):
        other = create_portfolio_context()
        assert other.portfolio.list_holdings() == []
        assert other.journal.list_purchases(portfolio_only=False) == []
        assert other.receipts.list_for_symbol("AAPL") == []
        assert other.dividends.list_dividends() == []
        assert other.deposits.list_deposits() == []

        different_cash = sample.replace(
            'Cash Dividend USD 0.25 per Share",2.50', 'Cash Dividend USD 0.30 per Share",3.00'
        )
        second = apply_import(different_cash, mode=ImportMode.REPLACE)
        assert second.dividends_imported == 2
        assert other.receipts.total_for_symbol("AAPL") == pytest.approx(3.00)

    with bind_background_user_id(pg_user_id):
        first_portfolio = create_portfolio_context()
        assert {h.symbol for h in first_portfolio.portfolio.list_holdings()} == {"AAPL", "MSFT"}
        assert first_portfolio.receipts.total_for_symbol("AAPL") == pytest.approx(2.50)
        assert first_portfolio.journal.list_purchases(portfolio_only=False) == journal_before

    with get_connection() as connection:
        row = connection.execute(
            "SELECT document FROM stock_documents WHERE symbol = %s", ("AAPL",)
        ).fetchone()
    assert row["document"]["symbol"] == "AAPL"
    assert all(not key.startswith("portfolio_") for key in row["document"])
    assert "in_portfolio" not in row["document"]


def test_broker_replace_rolls_back_and_other_readers_see_committed_holdings(
    pg_user_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    import pandas as pd

    from auth.user_context import bind_background_user_id
    from services.portfolio_broker_import_service import ImportMode, apply_import
    from services.portfolio_context import create_portfolio_context

    monkeypatch.setattr(
        "utils.yfinance_history.fetch_price_history", lambda *args, **kwargs: pd.DataFrame()
    )
    monkeypatch.setattr("data_ingestion.providers.stooq.StooqProvider.fetch", lambda *_: None)
    sample = (
        Path(__file__).resolve().parents[1] / "fixtures" / "ibkr_activity_sample.csv"
    ).read_text(encoding="utf-8")
    db_path = tmp_path / "portfolio.db"
    legacy_marker = db_path.with_name(f"portfolio.db.{pg_user_id}.replace-recovery.json")

    def read_holdings() -> set[str]:
        with bind_background_user_id(pg_user_id):
            ctx = create_portfolio_context(db_path=db_path)
            return {holding.symbol for holding in ctx.portfolio.list_holdings()}

    def fail_after_clear(message: str, _fraction: float) -> None:
        if message == "Opening portfolio stores…":
            assert not legacy_marker.exists()
            raise RuntimeError("injected failure after clear")

    with bind_background_user_id(pg_user_id):
        ctx = create_portfolio_context(db_path=db_path)
        ctx.portfolio.upsert_holding("VZ", shares=2, avg_cost_per_share=40.0)
        with pytest.raises(RuntimeError, match="injected failure after clear"):
            apply_import(
                sample, mode=ImportMode.REPLACE, db_path=db_path, progress=fail_after_clear
            )
        assert read_holdings() == {"VZ"}

        archived_snapshot = json.dumps(
            {"tables": [{"table": "holdings", "columns": [], "rows": []}]}
        )
        legacy_marker.write_text(archived_snapshot, encoding="utf-8")
        observed = []
        with ThreadPoolExecutor(max_workers=1) as reader:

            def observe_after_clear(message: str, _fraction: float) -> None:
                if message == "Opening portfolio stores…":
                    observed.append(reader.submit(read_holdings).result(timeout=5))

            result = apply_import(
                sample, mode=ImportMode.REPLACE, db_path=db_path, progress=observe_after_clear
            )

        assert result.accepted
        assert observed == [{"VZ"}]
        assert read_holdings() == {"AAPL", "MSFT"}
        assert legacy_marker.read_text(encoding="utf-8") == archived_snapshot
