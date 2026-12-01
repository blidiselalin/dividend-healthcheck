"""
Monthly account deposits and portfolio value snapshots (PostgreSQL or SQLite).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from config import DATA_DIR
from db.connection import open_portfolio_db, use_cloud_sql


def _default_db_path() -> Path:
    try:
        from auth.user_context import resolve_portfolio_db_path

        return resolve_portfolio_db_path()
    except Exception:
        return DATA_DIR / "portfolio.db"


def _default_seed() -> bool:
    return False


DEPOSITS_DB_PATH = DATA_DIR / "portfolio.db"

# (year, month, label, deposit_eur, deposit_usd, portfolio_eur)
DEPOSITS_SEED: list[tuple[int, int, str, float, float, float]] = [
    (2022, 12, "December 2022", 6800.00, 7215.89, 6691.00),
    (2023, 1, "January 2023", 1500.00, 1631.40, 8519.38),
    (2023, 2, "February 2023", 4000.00, 4279.60, 12213.37),
    (2023, 3, "March 2023", 3528.00, 3734.25, 15345.06),
    (2023, 4, "April 2023", 1506.08, 1626.94, 16851.22),
    (2023, 5, "May 2023", 2500.00, 2745.50, 18621.97),
    (2023, 6, "June 2023", 2000.00, 2192.80, 21227.30),
    (2023, 7, "July 2023", 1500.00, 1650.78, 23489.45),
    (2023, 8, "August 2023", 2000.00, 2196.26, 24962.17),
    (2023, 9, "September 2023", 1500.00, 1612.91, 25544.61),
    (2023, 10, "October 2023", 4500.00, 4771.89, 29479.00),
    (2023, 11, "November 2023", 1500.00, 1610.25, 32681.26),
    (2023, 12, "December 2023", 2500.00, 2726.75, 36543.80),
    (2024, 1, "January 2024", 1500.00, 1647.11, 38047.97),
    (2024, 2, "February 2024", 1500.00, 1620.75, 39585.49),
    (2024, 3, "March 2024", 2077.89, 2255.13, 43434.19),
    (2024, 4, "April 2024", 1600.00, 1734.05, 43377.98),
    (2024, 5, "May 2024", 1500.00, 1609.44, 46170.37),
    (2024, 6, "June 2024", 1500.00, 1632.20, 47603.12),
    (2024, 7, "July 2024", 2000.00, 2149.58, 52495.95),
    (2024, 8, "August 2024", 1500.00, 1637.85, 54942.85),
    (2024, 9, "September 2024", 1500.00, 1655.21, 57211.82),
    (2024, 10, "October 2024", 1500.00, 1642.20, 58395.46),
    (2024, 11, "November 2024", 1500.00, 1619.18, 63807.15),
    (2024, 12, "December 2024", 4500.00, 4729.10, 65006.66),
    (2025, 1, "January 2025", 2000.00, 2048.72, 68808.03),
    (2025, 2, "February 2025", 11800.00, 12343.27, 83338.68),
    (2025, 3, "March 2025", 1800.00, 1867.68, 83436.87),
    (2025, 4, "April 2025", 5360.25, 5919.32, 78763.73),
    (2025, 5, "May 2025", 3500.00, 3956.58, 82789.31),
    (2025, 6, "June 2025", 1500.00, 1732.55, 85439.23),
    (2025, 7, "July 2025", 1500.00, 1759.53, 88071.88),
    (2025, 8, "August 2025", 1500.00, 1737.45, 93188.74),
    (2025, 9, "September 2025", 1500.00, 1744.97, 95514.36),
    (2025, 10, "October 2025", 1500.00, 1759.95, 98356.58),
    (2025, 11, "November 2025", 1500.00, 1738.80, 99742.56),
    (2025, 12, "December 2025", 1000.00, 1160.67, 99084.96),
    (2026, 1, "January 2026", 1498.85, 1575.00, 105633.31),
    (2026, 2, "February 2026", 1687.88, 2000.00, 113902.50),
    (2026, 3, "March 2026", 4251.90, 5000.00, 115409.14),
    (2026, 4, "April 2026", 0.00, 0.00, 117565.63),
    (2026, 5, "May 2026", 4111.60, 4821.01, 0.00),
]


@dataclass(frozen=True)
class MonthlyDeposit:
    """One month of deposits and portfolio snapshot."""

    period: date
    label: str
    deposit_eur: float
    deposit_usd: float
    portfolio_eur: float
    sort_order: int

    @property
    def period_key(self) -> str:
        return self.period.strftime("%Y-%m")


def _deposit_inception_period(deposits: list[MonthlyDeposit]) -> date | None:
    """First calendar month with a positive deposit inflow."""
    inception: date | None = None
    for item in deposits:
        if item.deposit_eur > 0.01 or item.deposit_usd > 0.01:
            candidate = date(item.period.year, item.period.month, 1)
            if inception is None or candidate < inception:
                inception = candidate
    return inception


def _merge_deposit_totals(
    existing: MonthlyDeposit,
    *,
    deposit_eur: float,
    deposit_usd: float,
    native_eur: float,
    native_usd: float,
) -> tuple[float, float]:
    """Combine stored and incoming month totals for IBKR merge imports."""
    incoming_full_month = native_eur > 0.01 and native_usd > 0.01
    incoming_eur_only = native_eur > 0.01 and native_usd <= 0.01
    incoming_usd_only = native_usd > 0.01 and native_eur <= 0.01
    existing_has_eur = existing.deposit_eur > 0.01
    existing_has_usd = existing.deposit_usd > 0.01

    if incoming_full_month:
        return round(deposit_eur, 2), round(deposit_usd, 2)

    complementary = (incoming_usd_only and existing_has_eur and not existing_has_usd) or (
        incoming_eur_only and existing_has_usd and not existing_has_eur
    )
    if complementary:
        return (
            round(existing.deposit_eur + deposit_eur, 2),
            round(existing.deposit_usd + deposit_usd, 2),
        )

    same_currency_overlap = (incoming_eur_only and existing_has_eur and not existing_has_usd) or (
        incoming_usd_only and existing_has_usd and not existing_has_eur
    )
    if same_currency_overlap:
        return (
            round(max(existing.deposit_eur, deposit_eur), 2),
            round(max(existing.deposit_usd, deposit_usd), 2),
        )

    incoming_dominates = (
        deposit_eur >= existing.deposit_eur - 0.01
        and deposit_usd >= (existing.deposit_usd - 0.01)
        and (deposit_eur > existing.deposit_eur + 0.01 or deposit_usd > existing.deposit_usd + 0.01)
    )
    if incoming_dominates:
        return round(deposit_eur, 2), round(deposit_usd, 2)

    if existing_has_eur and existing_has_usd and deposit_eur > 0.01 and deposit_usd > 0.01:
        # Keep both amounts from the same observation; independent maxima can
        # manufacture a pair that neither statement reported.
        chosen = (
            (deposit_eur, deposit_usd)
            if deposit_usd > existing.deposit_usd
            else (
                existing.deposit_eur,
                existing.deposit_usd,
            )
        )
        return round(chosen[0], 2), round(chosen[1], 2)

    return (
        round(existing.deposit_eur + deposit_eur, 2),
        round(existing.deposit_usd + deposit_usd, 2),
    )


def _align_deposit_currency_pair(
    deposit_eur: float,
    deposit_usd: float,
    *,
    eur_per_usd: float | None,
) -> tuple[float, float]:
    """Keep EUR/USD totals representing the same month amount when FX is known."""
    if deposit_eur > 0.01 and eur_per_usd and eur_per_usd > 0:
        return round(deposit_eur, 2), round(deposit_eur / eur_per_usd, 2)
    if deposit_usd > 0.01 and eur_per_usd and eur_per_usd > 0:
        return round(deposit_usd * eur_per_usd, 2), round(deposit_usd, 2)
    return round(deposit_eur, 2), round(deposit_usd, 2)


class DepositsStore:
    """Read monthly deposit records from SQLite (same DB as holdings)."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        seed: bool | None = None,
    ) -> None:
        self.db_path = Path(db_path or _default_db_path())
        if not use_cloud_sql():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()
        do_seed = _default_seed() if seed is None else seed
        if do_seed:
            self._seed_if_empty()

    def _connect(self) -> Any:
        return open_portfolio_db(self.db_path)

    def _ensure_schema(self) -> None:
        if use_cloud_sql():
            return
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS monthly_deposits (
                  period_key TEXT PRIMARY KEY,
                  year INTEGER NOT NULL,
                  month INTEGER NOT NULL,
                  label TEXT NOT NULL,
                  deposit_eur REAL NOT NULL,
                  deposit_usd REAL NOT NULL,
                  portfolio_eur REAL NOT NULL,
                  sort_order INTEGER NOT NULL
                )
                """
            )

    def _seed_if_empty(self) -> None:
        with self._connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM monthly_deposits").fetchone()[0]
            if count:
                return
            rows = [
                (
                    f"{year:04d}-{month:02d}",
                    year,
                    month,
                    label,
                    deposit_eur,
                    deposit_usd,
                    portfolio_eur,
                    index,
                )
                for index, (
                    year,
                    month,
                    label,
                    deposit_eur,
                    deposit_usd,
                    portfolio_eur,
                ) in enumerate(DEPOSITS_SEED, start=1)
            ]
            connection.executemany(
                """
                INSERT INTO monthly_deposits (
                  period_key, year, month, label,
                  deposit_eur, deposit_usd, portfolio_eur, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def list_deposits(self) -> list[MonthlyDeposit]:
        with self._connect() as connection:
            if connection.is_postgres:
                rows = connection.execute(
                    """
                    SELECT year, month, label, deposit_eur, deposit_usd, portfolio_eur, sort_order
                    FROM monthly_deposits
                    WHERE user_id = ?
                    ORDER BY sort_order
                    """,
                    (connection.user_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT year, month, label, deposit_eur, deposit_usd, portfolio_eur, sort_order
                    FROM monthly_deposits
                    ORDER BY sort_order
                    """
                ).fetchall()

        return [
            MonthlyDeposit(
                period=date(row["year"], row["month"], 1),
                label=row["label"],
                deposit_eur=float(row["deposit_eur"]),
                deposit_usd=float(row["deposit_usd"]),
                portfolio_eur=float(row["portfolio_eur"]),
                sort_order=int(row["sort_order"]),
            )
            for row in rows
        ]

    def save_portfolio_valuation(
        self, deposit: MonthlyDeposit, portfolio_eur: float, *, new_month: bool
    ) -> bool:
        """Update a valuation without overwriting or recreating an edited deposit row."""
        with self._connect() as connection:
            user_values = (connection.user_id,) if connection.is_postgres else ()
            if new_month:
                user_column = "user_id, " if connection.is_postgres else ""
                user_placeholder = "?, " if connection.is_postgres else ""
                cursor = connection.execute(
                    f"""
                    INSERT INTO monthly_deposits (
                        {user_column}period_key, year, month, label,
                        deposit_eur, deposit_usd, portfolio_eur, sort_order
                    ) VALUES ({user_placeholder}?, ?, ?, ?, 0, 0, ?, ?)
                    ON CONFLICT ({user_column}period_key) DO NOTHING
                    """,
                    (
                        *user_values,
                        deposit.period_key,
                        deposit.period.year,
                        deposit.period.month,
                        deposit.label,
                        portfolio_eur,
                        deposit.sort_order,
                    ),
                )
            else:
                user_filter = "user_id = ? AND " if connection.is_postgres else ""
                cursor = connection.execute(
                    f"""
                    UPDATE monthly_deposits SET portfolio_eur = ?
                    WHERE {user_filter}period_key = ? AND portfolio_eur = ?
                    """,
                    (portfolio_eur, *user_values, deposit.period_key, deposit.portfolio_eur),
                )
            return bool(cursor.rowcount)

    def upsert_deposit(
        self,
        *,
        year: int,
        month: int,
        label: str,
        deposit_eur: float,
        deposit_usd: float,
        portfolio_eur: float,
    ) -> MonthlyDeposit:
        period_key = f"{year:04d}-{month:02d}"
        with self._connect() as connection:
            if connection.is_postgres:
                existing = connection.execute(
                    "SELECT sort_order FROM monthly_deposits WHERE user_id = ? AND period_key = ?",
                    (connection.user_id, period_key),
                ).fetchone()
            else:
                existing = connection.execute(
                    "SELECT sort_order FROM monthly_deposits WHERE period_key = ?",
                    (period_key,),
                ).fetchone()
            if existing:
                if connection.is_postgres:
                    connection.execute(
                        """
                        UPDATE monthly_deposits SET
                          year = ?, month = ?, label = ?,
                          deposit_eur = ?, deposit_usd = ?, portfolio_eur = ?
                        WHERE user_id = ? AND period_key = ?
                        """,
                        (
                            year,
                            month,
                            label,
                            deposit_eur,
                            deposit_usd,
                            portfolio_eur,
                            connection.user_id,
                            period_key,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE monthly_deposits SET
                          year = ?, month = ?, label = ?,
                          deposit_eur = ?, deposit_usd = ?, portfolio_eur = ?
                        WHERE period_key = ?
                        """,
                        (
                            year,
                            month,
                            label,
                            deposit_eur,
                            deposit_usd,
                            portfolio_eur,
                            period_key,
                        ),
                    )
                sort_order = int(existing["sort_order"])
            else:
                if connection.is_postgres:
                    max_order = connection.execute(
                        "SELECT COALESCE(MAX(sort_order), 0) + 1 AS next_order "
                        "FROM monthly_deposits WHERE user_id = ?",
                        (connection.user_id,),
                    ).fetchone()
                    sort_order = int(max_order["next_order"])
                    connection.execute(
                        """
                        INSERT INTO monthly_deposits (
                          user_id, period_key, year, month, label,
                          deposit_eur, deposit_usd, portfolio_eur, sort_order
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            connection.user_id,
                            period_key,
                            year,
                            month,
                            label,
                            deposit_eur,
                            deposit_usd,
                            portfolio_eur,
                            sort_order,
                        ),
                    )
                else:
                    max_order = connection.execute(
                        "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM monthly_deposits"
                    ).fetchone()[0]
                    sort_order = int(max_order)
                    connection.execute(
                        """
                        INSERT INTO monthly_deposits (
                          period_key, year, month, label,
                          deposit_eur, deposit_usd, portfolio_eur, sort_order
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            period_key,
                            year,
                            month,
                            label,
                            deposit_eur,
                            deposit_usd,
                            portfolio_eur,
                            sort_order,
                        ),
                    )

        for deposit in self.list_deposits():
            if deposit.period_key == period_key:
                return deposit
        raise RuntimeError(f"Failed to save deposit for {period_key}")

    def sync_deposit(
        self,
        *,
        year: int,
        month: int,
        label: str,
        deposit_eur: float,
        deposit_usd: float,
        portfolio_eur: float,
    ) -> str:
        """Insert or update one month. Returns ``added``, ``updated``, or ``unchanged``."""
        period_key = f"{year:04d}-{month:02d}"
        existing = next(
            (item for item in self.list_deposits() if item.period_key == period_key),
            None,
        )
        if existing is None:
            self.upsert_deposit(
                year=year,
                month=month,
                label=label,
                deposit_eur=deposit_eur,
                deposit_usd=deposit_usd,
                portfolio_eur=portfolio_eur,
            )
            return "added"

        if (
            existing.label == label
            and abs(existing.deposit_eur - deposit_eur) < 0.01
            and abs(existing.deposit_usd - deposit_usd) < 0.01
            and abs(existing.portfolio_eur - portfolio_eur) < 0.01
        ):
            return "unchanged"

        self.upsert_deposit(
            year=year,
            month=month,
            label=label,
            deposit_eur=deposit_eur,
            deposit_usd=deposit_usd,
            portfolio_eur=portfolio_eur,
        )
        return "updated"

    def merge_deposit(
        self,
        *,
        year: int,
        month: int,
        label: str,
        deposit_eur: float,
        deposit_usd: float,
        portfolio_eur: float,
        native_eur: float = 0.0,
        native_usd: float = 0.0,
        eur_per_usd: float | None = None,
    ) -> str:
        """
        Merge one month's IBKR deposit totals into storage.

        - Appends when incoming is a complementary single-currency partial (EUR + USD).
        - Replaces when incoming is a full dual-currency restatement or a larger total.
        - Uses the larger total for overlapping same-currency statements (not a sum).
        - Skips creating new zero-deposit months.
        """
        period_key = f"{year:04d}-{month:02d}"
        has_inflow = deposit_eur > 0.01 or deposit_usd > 0.01
        existing = next(
            (item for item in self.list_deposits() if item.period_key == period_key),
            None,
        )
        if existing is None:
            if not has_inflow:
                if portfolio_eur > 0.01:
                    self.upsert_deposit(
                        year=year,
                        month=month,
                        label=label,
                        deposit_eur=0.0,
                        deposit_usd=0.0,
                        portfolio_eur=portfolio_eur,
                    )
                    return "added"
                return "unchanged"
            self.upsert_deposit(
                year=year,
                month=month,
                label=label,
                deposit_eur=deposit_eur,
                deposit_usd=deposit_usd,
                portfolio_eur=portfolio_eur,
            )
            return "added"

        portfolio_out = portfolio_eur if portfolio_eur > 0 else existing.portfolio_eur
        if not has_inflow:
            if abs(existing.portfolio_eur - portfolio_out) >= 0.01:
                self.upsert_deposit(
                    year=year,
                    month=month,
                    label=existing.label,
                    deposit_eur=existing.deposit_eur,
                    deposit_usd=existing.deposit_usd,
                    portfolio_eur=portfolio_out,
                )
                return "updated"
            return "unchanged"
        if (
            abs(existing.deposit_eur - deposit_eur) < 0.01
            and abs(existing.deposit_usd - deposit_usd) < 0.01
            and abs(existing.portfolio_eur - portfolio_out) < 0.01
        ):
            return "unchanged"

        if (
            deposit_eur <= existing.deposit_eur + 0.01
            and deposit_usd <= existing.deposit_usd + 0.01
            and (
                deposit_eur < existing.deposit_eur - 0.01
                or deposit_usd < existing.deposit_usd - 0.01
            )
        ):
            if abs(existing.portfolio_eur - portfolio_out) >= 0.01:
                self.upsert_deposit(
                    year=year,
                    month=month,
                    label=existing.label,
                    deposit_eur=existing.deposit_eur,
                    deposit_usd=existing.deposit_usd,
                    portfolio_eur=portfolio_out,
                )
                return "updated"
            return "unchanged"

        full_restatement = native_eur > 0.01 and native_usd > 0.01
        crossed = (
            deposit_eur > existing.deposit_eur + 0.01 and deposit_usd < existing.deposit_usd - 0.01
        ) or (
            deposit_eur < existing.deposit_eur - 0.01 and deposit_usd > existing.deposit_usd + 0.01
        )
        if (
            crossed
            and not full_restatement
            and min(existing.deposit_eur, existing.deposit_usd, deposit_eur, deposit_usd) > 0.01
        ):
            if abs(existing.portfolio_eur - portfolio_out) >= 0.01:
                self.upsert_deposit(
                    year=year,
                    month=month,
                    label=existing.label,
                    deposit_eur=existing.deposit_eur,
                    deposit_usd=existing.deposit_usd,
                    portfolio_eur=portfolio_out,
                )
            return "conflict"

        combined_eur, combined_usd = _merge_deposit_totals(
            existing,
            deposit_eur=deposit_eur,
            deposit_usd=deposit_usd,
            native_eur=native_eur,
            native_usd=native_usd,
        )
        complementary = (
            native_usd > 0.01
            and native_eur <= 0.01
            and existing.deposit_eur > 0.01
            and existing.deposit_usd <= 0.01
        ) or (
            native_eur > 0.01
            and native_usd <= 0.01
            and existing.deposit_usd > 0.01
            and existing.deposit_eur <= 0.01
        )
        if complementary:
            combined_eur, combined_usd = _align_deposit_currency_pair(
                combined_eur, combined_usd, eur_per_usd=eur_per_usd
            )

        if (
            abs(existing.deposit_eur - combined_eur) < 0.01
            and abs(existing.deposit_usd - combined_usd) < 0.01
            and abs(existing.portfolio_eur - portfolio_out) < 0.01
        ):
            return "unchanged"

        self.upsert_deposit(
            year=year,
            month=month,
            label=label or existing.label,
            deposit_eur=combined_eur,
            deposit_usd=combined_usd,
            portfolio_eur=portfolio_out,
        )
        return "updated"

    def delete_deposit(self, period_key: str) -> bool:
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    "DELETE FROM monthly_deposits WHERE user_id = ? AND period_key = ?",
                    (connection.user_id, period_key),
                )
            else:
                cursor = connection.execute(
                    "DELETE FROM monthly_deposits WHERE period_key = ?",
                    (period_key,),
                )
            return bool(cursor.rowcount > 0)

    def delete_all(self) -> int:
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    "DELETE FROM monthly_deposits WHERE user_id = ?",
                    (connection.user_id,),
                )
            else:
                cursor = connection.execute("DELETE FROM monthly_deposits")
            return int(cursor.rowcount or 0)

    def delete_deposits_in_range(
        self,
        start_year: int,
        start_month: int,
        end_year: int,
        end_month: int,
    ) -> int:
        """Remove deposit rows whose period_key falls within the inclusive month range."""
        start_key = f"{start_year:04d}-{start_month:02d}"
        end_key = f"{end_year:04d}-{end_month:02d}"
        with self._connect() as connection:
            if connection.is_postgres:
                cursor = connection.execute(
                    """
                    DELETE FROM monthly_deposits
                    WHERE user_id = ? AND period_key >= ? AND period_key <= ?
                    """,
                    (connection.user_id, start_key, end_key),
                )
            else:
                cursor = connection.execute(
                    """
                    DELETE FROM monthly_deposits
                    WHERE period_key >= ? AND period_key <= ?
                    """,
                    (start_key, end_key),
                )
            return int(cursor.rowcount or 0)

    def fill_calendar_gaps(
        self,
        *,
        range_start: date | None = None,
        range_end: date | None = None,
    ) -> int:
        """
        Insert zero-deposit rows for every calendar month between bounds.

        Returns the number of months added.
        """
        deposits = self.list_deposits()
        if not deposits:
            return 0

        existing = {(item.period.year, item.period.month) for item in deposits}
        inception = _deposit_inception_period(deposits)
        start = range_start or inception or min(item.period for item in deposits)
        stored_end = max(item.period for item in deposits)
        today_month = date.today().replace(day=1)
        end = range_end or max(stored_end, today_month)
        added = 0
        year, month = start.year, start.month
        end_key = (end.year, end.month)
        while (year, month) <= end_key:
            if (year, month) not in existing:
                self.upsert_deposit(
                    year=year,
                    month=month,
                    label=f"{calendar.month_name[month]} {year}",
                    deposit_eur=0.0,
                    deposit_usd=0.0,
                    portfolio_eur=0.0,
                )
                added += 1
            month += 1
            if month > 12:
                month = 1
                year += 1
        if added:
            self.resequence_sort_order()
        return added

    def resequence_sort_order(self) -> None:
        """Renumber sort_order chronologically by year and month."""
        with self._connect() as connection:
            if connection.is_postgres:
                rows = connection.execute(
                    """
                    SELECT period_key FROM monthly_deposits
                    WHERE user_id = ?
                    ORDER BY year, month
                    """,
                    (connection.user_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT period_key FROM monthly_deposits ORDER BY year, month"
                ).fetchall()
            for order, row in enumerate(rows, start=1):
                period_key = row["period_key"] if hasattr(row, "keys") else row[0]
                if connection.is_postgres:
                    connection.execute(
                        """
                        UPDATE monthly_deposits SET sort_order = ?
                        WHERE user_id = ? AND period_key = ?
                        """,
                        (order, connection.user_id, period_key),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE monthly_deposits SET sort_order = ?
                        WHERE period_key = ?
                        """,
                        (order, period_key),
                    )
