"""015: время покупки и время выплаты начисления.

* время выплаты есть только у выплаченного; у прежних строк оба неизвестны;
* upgrade на базе с начислениями их не меняет, downgrade возвращает схему 014.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def test_time_goes_with_the_paid_status_only(pg):
    pg.accrual(pg.user(), pg.campaign(), transaction_id="tx-1")
    too_early = "UPDATE cashback_accruals SET paid_at = now()"
    assert isinstance(pg.error(too_early), psycopg2.errors.CheckViolation)
    pg.rows("UPDATE cashback_accruals SET status = 'PAID', paid_at = now()")
    assert isinstance(
        pg.error("UPDATE cashback_accruals SET status = 'PENDING'"), psycopg2.errors.CheckViolation
    )


def test_upgrade_downgrade_upgrade_with_accruals(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "014")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        user_id, campaign_id = pg.user(), pg.campaign()
        for tx in ("tx-pending", "tx-paid"):
            pg.accrual(user_id, campaign_id, transaction_id=tx)
        pg.rows("UPDATE cashback_accruals SET status = 'PAID' WHERE transaction_id = 'tx-paid'")
        conn.commit()

        def ledger(columns: str) -> list[tuple]:
            rows = pg.rows(f"SELECT {columns} FROM cashback_accruals ORDER BY transaction_id")
            conn.commit()  # не держать блокировку, пока идёт миграция
            return rows

        before = ledger("transaction_id, status::text")
        assert before == [("tx-paid", "PAID"), ("tx-pending", "PENDING")]
        run_alembic(fresh_dsn, "upgrade", "015")
        assert ledger("transaction_id, status::text") == before
        assert ledger("transaction_at, paid_at") == [(None, None), (None, None)]
        run_alembic(fresh_dsn, "downgrade", "014")
        assert ledger("transaction_id, status::text") == before
        run_alembic(fresh_dsn, "upgrade", "head")
        assert ledger("transaction_at, paid_at") == [(None, None), (None, None)]
    finally:
        conn.close()
