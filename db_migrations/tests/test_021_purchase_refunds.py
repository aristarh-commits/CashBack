"""021: возвраты покупок.

* сумма возврата положительна, один возврат записывается один раз;
* выплаченная сумма есть только у выплаченного, вернуть больше покупки нельзя;
* находка сверки закрывается, когда покупку вернули целиком — её же покупатель;
* upgrade на базе с начислениями их не меняет, downgrade возвращает схему 020.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

REFUND = (
    "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at) "
    "VALUES (%s, %s, %s, %s, now())"
)


def test_refund_is_positive_and_recorded_once(pg):
    user_id = pg.user()
    pg.rows(REFUND, "rf-1", "tx-unknown", user_id, 100)
    assert isinstance(
        pg.error(REFUND, "rf-1", "tx-other", user_id, 1), psycopg2.errors.UniqueViolation
    )
    assert isinstance(
        pg.error(REFUND, "rf-2", "tx-other", user_id, 0), psycopg2.errors.CheckViolation
    )


def test_accrual_amounts_are_guarded(pg):
    pg.accrual(pg.user(), pg.campaign(), transaction_id="tx-1")
    for bad in (
        "paid_amount = 1",  # ещё не выплачено
        "refunded_amount = transaction_amount + 1",
        "refunded_amount = -1",
    ):
        error = pg.error(f"UPDATE cashback_accruals SET {bad}")
        assert isinstance(error, psycopg2.errors.CheckViolation), bad
    pg.rows(
        "UPDATE cashback_accruals SET status = 'PAID', paid_at = now(), "
        "paid_amount = cashback_amount, refunded_amount = transaction_amount"
    )


def test_finding_is_closed_by_a_full_refund_of_its_buyer(pg):
    user_id, stranger, campaign_id = pg.user(), pg.user(), pg.campaign()
    pg.rows(
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback, "
        "transaction_at) VALUES ('tx-1', %s, 1000, 50, %s)",
        pg.recommendation(user_id, campaign_id),
        NOW,
    )

    def is_open() -> bool:
        return pg.rows("SELECT count(*) FROM unpaid_purchases_open") == [(1,)]

    pg.rows(REFUND, "rf-1", "tx-1", stranger, 1000)
    pg.rows(REFUND, "rf-2", "tx-1", user_id, 999.99)
    assert is_open()
    pg.rows(REFUND, "rf-3", "tx-1", user_id, 0.01)
    assert not is_open()


def test_upgrade_downgrade_upgrade_with_accruals(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "020")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)

        def rows(sql: str) -> list[tuple]:
            found = pg.rows(sql)
            conn.commit()  # не держать блокировку, пока идёт миграция
            return found

        view = "SELECT pg_get_viewdef('unpaid_purchases_open'::regclass)"
        columns = (
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'cashback_accruals' ORDER BY ordinal_position"
        )
        pg.accrual(pg.user(), pg.campaign(), transaction_id="tx-1")
        amounts = "SELECT transaction_amount, cashback_amount, status::text FROM cashback_accruals"
        before = rows(amounts), rows(view), rows(columns)

        run_alembic(fresh_dsn, "upgrade", "021")
        assert rows(amounts) == before[0]
        assert rows(
            "SELECT refunded_amount, refunded_cashback, paid_amount FROM cashback_accruals"
        ) == [(0, 0, None)]
        run_alembic(fresh_dsn, "downgrade", "020")
        assert (rows(amounts), rows(view), rows(columns)) == before
        assert rows("SELECT to_regclass('purchase_refunds')") == [(None,)]
        run_alembic(fresh_dsn, "upgrade", "head")
        assert rows(amounts) == before[0]
    finally:
        conn.close()
