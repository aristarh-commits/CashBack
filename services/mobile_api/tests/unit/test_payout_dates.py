"""Дата выплаты кэшбэка: то же правило, что у campaign_manager.

Суммы по датам и история — на настоящем Postgres
(tests/integration/test_offer_lifecycle.py).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from app.api import mobile

SCHEDULING = Path(__file__).resolve().parents[3] / "campaign_manager" / "app" / "scheduling.py"


@pytest.mark.parametrize(
    ("purchased", "today", "expected"),
    [
        ("2026-12-05", "2026-12-24", "2027-01-01"),
        ("2026-12-31", "2026-12-31", "2027-01-01"),
        ("2027-01-31", "2027-01-31", "2027-02-01"),
        ("2028-02-29", "2028-02-29", "2028-03-01"),
        # Срок уже прошёл: опоздавшая покупка придёт в ближайший час.
        ("2026-12-31", "2027-01-01", "2027-01-01"),
        ("2026-11-30", "2026-12-24", "2026-12-24"),
    ],
)
def test_payout_is_on_the_first_of_the_next_month(purchased, today, expected):
    got = mobile._payout_date(date.fromisoformat(purchased), date.fromisoformat(today))
    assert got == date.fromisoformat(expected)


def test_purchase_time_is_the_one_the_payout_job_uses():
    source = SCHEDULING.read_text(encoding="utf-8")
    pay_due = source[source.index("PAY_DUE_SQL = ") : source.index("BUDGET_EXPORT_SQL = ")]
    assert f"{mobile._PURCHASED_AT_SQL} < :month_start" in pay_due
