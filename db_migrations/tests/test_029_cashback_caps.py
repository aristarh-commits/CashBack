"""029: потолок кэшбэка за покупку и на клиента в месяц."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

TIERS = [
    {"min_amount": 0, "max_amount": 1000, "rate": 5},
    {"min_amount": 1000, "max_amount": None, "rate": 10},
]


def _calculated(pg, campaign_id: str, amount) -> Decimal:
    return pg.value("SELECT calculate_cashback(%s, '5411', %s)", campaign_id, amount)


def _paid(pg, campaign_id: str, user_id: str, amount, at=NOW) -> Decimal:
    return pg.value(
        "SELECT purchase_cashback(%s, %s, '5411', %s, %s)", campaign_id, user_id, amount, at
    )


def _gets(pg, user_id: str, at=NOW) -> set[str]:
    rows = pg.rows(
        "SELECT campaign_id::text FROM eligible_campaigns(%s, '5411', NULL, %s)", user_id, at
    )
    return {row[0] for row in rows}


def test_purchase_cap_cuts_the_cashback(pg):
    flat, tiered = pg.campaign(max_purchase=2000), pg.campaign(tiers=TIERS, max_purchase=300)
    unlimited = pg.campaign()
    assert _calculated(pg, flat, 1_000_000) == Decimal("2000.00")  # было бы 50 000
    assert _calculated(pg, flat, 1000) == Decimal("50.00")
    assert _calculated(pg, tiered, 2000) == Decimal("150.00")  # 50 + 100
    assert _calculated(pg, tiered, 100_000) == Decimal("300.00")
    assert _calculated(pg, unlimited, 1_000_000) == Decimal("50000.00")


def test_month_cap_leaves_the_rest_to_the_customer(pg):
    campaign, other = pg.campaign(max_month=120), pg.campaign(max_month=120)
    user, neighbour = pg.user(), pg.user()
    assert _paid(pg, campaign, user, 10_000) == Decimal("120.00")

    pg.accrual(user, campaign, cashback=70)
    assert _paid(pg, campaign, user, 10_000) == Decimal("50.00")  # до предела, а не отказ
    assert _paid(pg, campaign, user, 100) == Decimal("5.00")
    # чужие начисления и другие кампании предел не расходуют
    assert _paid(pg, campaign, neighbour, 10_000) == Decimal("120.00")
    assert _paid(pg, other, user, 10_000) == Decimal("120.00")
    assert _gets(pg, user) == {campaign, other}

    pg.accrual(user, campaign, cashback=50)
    assert _paid(pg, campaign, user, 10_000) == 0
    # предел выбран — кампанию этому клиенту больше не предлагают
    assert _gets(pg, user) == {other}
    assert _gets(pg, neighbour) == {campaign, other}

    pg.rows(  # покупку вернули — место освободилось
        "UPDATE cashback_accruals SET cashback_amount = 0 "
        "WHERE campaign_id = %s AND cashback_amount = 50",
        campaign,
    )
    assert _paid(pg, campaign, user, 10_000) == Decimal("50.00")
    assert _gets(pg, user) == {campaign, other}


def test_both_caps_apply_together(pg):
    campaign, user = pg.campaign(max_purchase=80, max_month=100), pg.user()
    assert _paid(pg, campaign, user, 10_000) == Decimal("80.00")
    pg.accrual(user, campaign, cashback=80)
    assert _paid(pg, campaign, user, 10_000) == Decimal("20.00")


def test_month_is_the_moscow_month_of_the_purchase(pg):
    now = pg.value("SELECT now()")
    msk = timezone(timedelta(hours=3))
    month = now.astimezone(msk).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = now - timedelta(days=90)
    campaign = pg.campaign(max_month=100, start=start, end=now + timedelta(days=90))
    user = pg.user()

    def accrue(cashback: int, *, purchased: datetime | None, accrued: datetime) -> None:
        pg.accrual(user, campaign, cashback=cashback, accrued_at=accrued)
        pg.rows(
            "UPDATE cashback_accruals SET transaction_at = %s "
            "WHERE campaign_id = %s AND cashback_amount = %s",
            purchased,
            campaign,
            cashback,
        )

    last_month = month - timedelta(seconds=1)
    # Куплено в прошлом месяце, начислено в этом: предел прошлого месяца.
    accrue(30, purchased=last_month, accrued=now)
    assert _paid(pg, campaign, user, 10_000, at=now) == Decimal("100.00")
    assert _paid(pg, campaign, user, 10_000, at=last_month) == Decimal("70.00")

    # Первая секунда месяца по Москве — это ещё прошлый день по UTC.
    accrue(20, purchased=month, accrued=now)
    assert _paid(pg, campaign, user, 10_000, at=now) == Decimal("80.00")
    # Время покупки неизвестно (до миграции 015) — месяц начисления.
    accrue(10, purchased=None, accrued=now)
    # Дата из будущего предел не обходит: это месяц начисления.
    accrue(5, purchased=now + timedelta(days=40), accrued=now)
    assert _paid(pg, campaign, user, 10_000, at=now) == Decimal("65.00")
    assert _paid(pg, campaign, user, 10_000, at=now + timedelta(days=40)) == Decimal("65.00")


@pytest.mark.parametrize("column", ["max_cashback_per_purchase", "max_cashback_per_month"])
def test_caps_are_positive_or_absent(pg, column):
    campaign = pg.campaign()
    pg.rows(f"UPDATE cashback_campaigns SET {column} = 0.01 WHERE campaign_id = %s", campaign)
    with pytest.raises(psycopg2.errors.CheckViolation):
        pg.rows(f"UPDATE cashback_campaigns SET {column} = 0 WHERE campaign_id = %s", campaign)


def test_downgrade_and_upgrade_keep_campaigns(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        with conn:
            campaign, user = pg.campaign(max_purchase=2000, max_month=3000), pg.user()
            assert _paid(pg, campaign, user, 1_000_000) == Decimal("2000.00")
        run_alembic(fresh_dsn, "downgrade", "028")
        with conn:
            assert _calculated(pg, campaign, 1_000_000) == Decimal("50000.00")
            assert _gets(pg, user) == {campaign}
        run_alembic(fresh_dsn, "upgrade", "head")
        with conn:  # существующие кампании остаются без предела
            assert _paid(pg, campaign, user, 1_000_000) == Decimal("50000.00")
            assert _gets(pg, user) == {campaign}
    finally:
        conn.close()
