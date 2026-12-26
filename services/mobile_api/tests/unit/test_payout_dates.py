"""Дата выплаты кэшбэка: то же правило, что у campaign_manager.

Суммы по датам и история — на настоящем Postgres
(tests/integration/test_offer_lifecycle.py).
"""

from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from pathlib import Path

import pytest
from app.api import mobile

CALENDAR = Path(__file__).resolve().parents[3] / "campaign_manager" / "app" / "payout_calendar.py"


@pytest.mark.parametrize(
    ("since", "today", "expected"),
    [
        ("2026-12-05", "2026-12-24", "2027-01-01"),
        ("2026-12-31", "2026-12-31", "2027-01-01"),
        ("2027-01-31", "2027-01-31", "2027-02-01"),
        ("2028-02-29", "2028-02-29", "2028-03-01"),
        # Срок наступил, а зачисление ещё не подтвердили.
        ("2026-12-31", "2027-01-01", "2027-01-01"),
        ("2026-12-31", "2027-01-09", "2027-01-01"),
        ("2026-10-31", "2026-12-24", "2026-12-01"),
    ],
)
def test_payout_is_on_the_first_of_the_next_month(since, today, expected):
    got = mobile._payout_date(date.fromisoformat(since), date.fromisoformat(today))
    assert got == date.fromisoformat(expected)


def test_same_dates_as_in_the_admin_panel():
    """Поддержка называет ту же дату, что видит клиент."""
    spec = importlib.util.spec_from_file_location("payout_calendar", CALENDAR)
    calendar = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(calendar)
    start = date(2026, 11, 28)
    for since in range(0, 70, 3):
        for later in range(0, 100, 3):
            bought = start + timedelta(days=since)
            today = bought + timedelta(days=later)
            assert mobile._payout_date(bought, today) == calendar.payout_date(bought, today)
