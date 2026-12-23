"""013: рабочий список ночной сверки.

* открыта — пока не закрыта вручную и не оплачены ни оффер, ни покупка;
* на оффер — одна открытая находка, после закрытия можно найти другую;
* закрыть без причины нельзя;
* upgrade → downgrade → upgrade возвращает схему 012.
"""

from __future__ import annotations

from datetime import timedelta

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration


def _finding(recommendation_id: str, transaction_id: str) -> tuple[str, tuple]:
    sql = (
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback, "
        "transaction_at) VALUES (%s, %s, 1000, 50, %s)"
    )
    return sql, (transaction_id, recommendation_id, NOW - timedelta(hours=2))


def _open(pg: Pg) -> list[str]:
    return [tx for (tx,) in pg.rows("SELECT transaction_id FROM unpaid_purchases_open ORDER BY 1")]


def _dismiss(pg: Pg, transaction_id: str) -> None:
    pg.rows(
        "UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'пауза кампании' "
        "WHERE transaction_id = %s",
        transaction_id,
    )


def test_finding_is_open_until_paid_or_dismissed(pg):
    user_id, campaign_id = pg.user(), pg.campaign()
    offers = [pg.recommendation(user_id, campaign_id) for _ in range(4)]
    for i, offer in enumerate(offers):
        sql, params = _finding(offer, f"tx-{i}")
        pg.rows(sql, *params)
    assert _open(pg) == ["tx-0", "tx-1", "tx-2", "tx-3"]
    assert pg.rows(
        "SELECT user_id::text, campaign_id::text, mcc_code::text, cashback "
        "FROM unpaid_purchases_open WHERE transaction_id = 'tx-0'"
    ) == [(user_id, campaign_id, "5411", 50)]

    # оплатили оффер (другой покупкой), саму покупку, закрыли вручную
    pg.accrual(user_id, campaign_id, recommendation_id=offers[0])
    pg.accrual(user_id, campaign_id, transaction_id="tx-1")
    _dismiss(pg, "tx-2")
    assert _open(pg) == ["tx-3"]


def test_one_open_finding_per_offer_and_dismissal_needs_a_reason(pg):
    offer = pg.recommendation(pg.user(), pg.campaign())
    sql, params = _finding(offer, "tx-first")
    pg.rows(sql, *params)
    second_sql, second = _finding(offer, "tx-second")
    assert isinstance(pg.error(second_sql, *second), psycopg2.errors.UniqueViolation)
    assert isinstance(
        pg.error("UPDATE unpaid_purchases SET dismissed_at = now()"),
        psycopg2.errors.CheckViolation,
    )
    _dismiss(pg, "tx-first")
    pg.rows(second_sql, *second)
    assert _open(pg) == ["tx-second"]


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def relations() -> set[str]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            return {
                name
                for (name,) in Pg(conn).rows(
                    "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public'"
                )
            }
        finally:
            conn.close()

    run_alembic(fresh_dsn, "upgrade", "012")
    before = relations()
    run_alembic(fresh_dsn, "upgrade", "013")
    added = relations() - before
    assert {"unpaid_purchases", "unpaid_purchases_open"} <= added
    run_alembic(fresh_dsn, "downgrade", "012")
    assert relations() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert added <= relations()
