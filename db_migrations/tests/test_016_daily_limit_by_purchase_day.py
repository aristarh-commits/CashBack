"""016: дневной лимит — по московским суткам и по дню покупки.

Границы суток и покупка «из будущего» — test_009_eligible_campaigns.py. Здесь —
расхождение дня покупки и дня начисления, индекс и смена схемы.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

DAY = timedelta(days=1)


def _late_accrual(pg, user_id, campaign_id, cashback, *, bought, accrued) -> None:
    tx = f"tx-{cashback}"
    pg.accrual(user_id, campaign_id, cashback=cashback, accrued_at=accrued, transaction_id=tx)
    pg.rows(
        "UPDATE cashback_accruals SET transaction_at = %s WHERE transaction_id = %s", bought, tx
    )


def _spent(pg, user_id, at) -> Decimal | None:
    """Расход дня; None — лимит дня выбран, кампания не платит."""
    rows = pg.rows("SELECT spent_today FROM eligible_campaigns(%s, '5411', NULL, %s)", user_id, at)
    return rows[0][0] if rows else None


def test_late_purchase_counts_on_its_own_day(pg):
    user_id, campaign_id = pg.user(), pg.campaign(daily_limit=300)
    _late_accrual(pg, user_id, campaign_id, 100, bought=NOW - 2 * DAY, accrued=NOW)
    _late_accrual(pg, user_id, campaign_id, 300, bought=NOW - DAY, accrued=NOW)

    assert _spent(pg, user_id, NOW - 2 * DAY) == Decimal("100.00")
    assert _spent(pg, user_id, NOW - DAY) is None  # лимит того дня выбран
    assert _spent(pg, user_id, NOW) == 0  # а сегодняшний не тронут


def test_purchase_from_the_future_counts_on_the_day_it_was_accrued(pg):
    user_id, campaign_id = pg.user(), pg.campaign(daily_limit=300)
    _late_accrual(pg, user_id, campaign_id, 120, bought=NOW + 3 * DAY, accrued=NOW)
    assert _spent(pg, user_id, NOW) == Decimal("120.00")


def test_daily_spend_is_read_by_index(pg):
    pg.rows("SET LOCAL enable_seqscan = off")
    lines = pg.rows(
        "EXPLAIN SELECT sum(a.cashback_amount) FROM cashback_accruals a "
        "WHERE a.campaign_id = %s "
        "AND LEAST(a.transaction_at, a.accrued_at) >= cashback_day_start(now())",
        pg.campaign(),
    )
    plan = "\n".join(row[0] for row in lines)
    # Обе части — условие индекса, а не фильтр прочитанных строк.
    condition = next(line for line in plan.splitlines() if "Index Cond" in line)
    assert "campaign_id" in condition and "LEAST" in condition, plan
    assert "ix_accruals_campaign_purchase_day" in plan


def test_upgrade_downgrade_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "015")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        user_id, campaign_id = pg.user(), pg.campaign(daily_limit=300)
        _late_accrual(pg, user_id, campaign_id, 100, bought=NOW - DAY, accrued=NOW)
        conn.commit()

        def state() -> tuple:
            spent = _spent(pg, user_id, NOW)
            indexes = {
                name
                for (name,) in pg.rows(
                    "SELECT indexname FROM pg_indexes WHERE indexname LIKE 'ix_accruals_campaign%%'"
                )
            }
            conn.commit()  # не держать блокировку, пока идёт миграция
            return spent, indexes

        before = (Decimal("100.00"), {"ix_accruals_campaign_day"})
        after = (Decimal("0"), {"ix_accruals_campaign_purchase_day"})
        assert state() == before
        run_alembic(fresh_dsn, "upgrade", "016")
        assert state() == after
        run_alembic(fresh_dsn, "downgrade", "015")
        assert state() == before
        assert pg.value("SELECT to_regproc('cashback_day_start')") is None
        conn.commit()
        run_alembic(fresh_dsn, "upgrade", "head")
        assert state() == after
    finally:
        conn.close()
