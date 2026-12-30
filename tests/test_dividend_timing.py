"""Dividend timing labels (upcoming vs paid)."""
# ruff: noqa: S101

from __future__ import annotations

from datetime import date

from services.dividend_timing import (
    ACCRUED_AWAITING,
    ACCRUED_UPCOMING,
    ESTIMATED_PAID,
    PAID,
    PAYMENT_DUE,
    TIMING_LABELS,
    UPCOMING_EX,
    classify_dividend_timing,
)


def test_upcoming_ex_date() -> None:
    today = date(2026, 5, 10)
    label = classify_dividend_timing(
        today=today,
        ex_date=date(2026, 5, 20),
        pay_date=date(2026, 6, 5),
    )
    assert label == TIMING_LABELS[UPCOMING_EX]


def test_ex_passed_payment_upcoming() -> None:
    today = date(2026, 5, 15)
    label = classify_dividend_timing(
        today=today,
        ex_date=date(2026, 5, 10),
        pay_date=date(2026, 5, 25),
    )
    assert "passed" in label.lower()


def test_only_receipts_are_labeled_posted_cash() -> None:
    today = date(2026, 5, 20)
    pay_date = date(2026, 5, 1)
    assert (
        classify_dividend_timing(today=today, pay_date=pay_date, status="received")
        == TIMING_LABELS[PAID]
    )
    assert classify_dividend_timing(today=today, pay_date=pay_date) == TIMING_LABELS[ESTIMATED_PAID]
    assert classify_dividend_timing(today=today, pay_date=today) == TIMING_LABELS[PAYMENT_DUE]


def test_accrual_timing_distinguishes_due_and_upcoming_payments() -> None:
    today = date(2026, 5, 20)
    assert (
        classify_dividend_timing(today=today, pay_date=today, status="accrued")
        == TIMING_LABELS[ACCRUED_AWAITING]
    )
    assert (
        classify_dividend_timing(today=today, pay_date=date(2026, 5, 21), status="accrued")
        == TIMING_LABELS[ACCRUED_UPCOMING]
    )


def test_market_history_past_payment_is_not_labeled_received() -> None:
    label = classify_dividend_timing(
        today=date(2026, 5, 20),
        ex_date=date(2026, 4, 1),
        pay_date=date(2026, 5, 1),
        status="estimated",
    )
    assert label == TIMING_LABELS[ESTIMATED_PAID]
