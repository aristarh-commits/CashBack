"""Карточка клиента: у каждого отказа есть текст, каждый просмотр записан."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from app.api import customers

REPO = Path(__file__).resolve().parents[4]
LISTENER = REPO / "services" / "transaction_listener" / "app"
MIGRATION = REPO / "db_migrations" / "migrations" / "versions" / "030_customer_card.py"
TZ = ZoneInfo("Europe/Moscow")


def test_every_refusal_of_the_listener_has_words():
    engine = (LISTENER / "accrual" / "engine.py").read_text(encoding="utf-8")
    listener = (LISTENER / "listener.py").read_text(encoding="utf-8")
    outcomes = set(re.findall(r'_skip\(\s*"([a-z_]+)"', engine))
    outcomes |= set(re.findall(r'Decision\(\s*"([a-z_]+)"', listener))
    [not_refused] = re.findall(r"_NOT_REFUSED = frozenset\(\{(.+?)\}\)", listener)
    assert "not_eligible" in outcomes and "bad_offer" in outcomes
    assert outcomes - set(re.findall(r'"([a-z_]+)"', not_refused)) == set(customers.REASONS)


def test_every_cause_of_the_database_has_words():
    codes = set(re.findall(r"THEN '([a-z_]+)'", MIGRATION.read_text(encoding="utf-8")))
    assert codes == set(customers.CAUSES)


@pytest.mark.parametrize(
    ("purchased", "today", "expected"),
    [
        ("2026-12-05T10:00:00+00:00", date(2026, 12, 20), date(2027, 1, 1)),
        ("2026-12-31T20:59:00+00:00", date(2026, 12, 31), date(2027, 1, 1)),
        # В Москве уже январь.
        ("2026-12-31T21:00:00+00:00", date(2027, 1, 1), date(2027, 2, 1)),
        # Начислили позже срока: выплатят в ближайший час.
        ("2026-12-05T10:00:00+00:00", date(2027, 1, 9), date(2027, 1, 9)),
    ],
)
def test_payout_date_of_a_pending_accrual(purchased, today, expected):
    row = {"status": "PENDING", "purchased_at": datetime.fromisoformat(purchased), "paid_at": None}
    assert customers._payout_date(row, TZ, today) == expected


def test_payout_date_of_other_accruals():
    row = {"purchased_at": datetime(2026, 11, 5, tzinfo=UTC), "paid_at": None}
    today = date(2026, 12, 20)
    assert customers._payout_date({**row, "status": "CANCELLED"}, TZ, today) is None
    paid = {**row, "status": "PAID", "paid_at": datetime(2026, 11, 30, 21, 5, tzinfo=UTC)}
    assert customers._payout_date(paid, TZ, today) == date(2026, 12, 1)
