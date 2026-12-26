"""033: последние 10 % бюджета — только для уже принятых предложений."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration


def _rows(pg, function: str, user_id: str, amount=None) -> list:
    return pg.rows(
        f"SELECT * FROM {function}(%s, '5411', %s, %s) ORDER BY campaign_id", user_id, amount, NOW
    )


def _ids(pg, function: str, user_id: str) -> set[str]:
    return {str(row[0]) for row in _rows(pg, function, user_id)}


@pytest.mark.parametrize(
    ("spent", "offered", "paid"),
    [
        (0, True, True),
        (899.99, True, True),
        (900, False, True),
        (999.99, False, True),
        (1000, False, False),
    ],
)
def test_reserve_pays_but_is_not_offered(pg, spent, offered, paid):
    campaign, user = pg.campaign(budget_total=1000, budget_spent=spent), pg.user()
    assert (campaign in _ids(pg, "offerable_campaigns", user)) is offered
    assert (campaign in _ids(pg, "eligible_campaigns", user)) is paid


def test_everything_else_is_the_same_rule(pg):
    """Остальные условия — из eligible_campaigns: строки совпадают целиком."""
    user = pg.user(segment_id=5, rfm_score=3)
    fits = pg.campaign(segments=[5], rfm_min=3, min_amount=500, rate=7)
    pg.campaign(segments=[6])
    pg.campaign(rfm_min=4)
    pg.campaign(status="PAUSED")
    pg.campaign(archived_at=NOW)
    offered = _rows(pg, "offerable_campaigns", user, 500)
    assert offered == _rows(pg, "eligible_campaigns", user, 500)
    assert [str(row[0]) for row in offered] == [fits]
    assert _rows(pg, "offerable_campaigns", user, 499) == []
    assert _rows(pg, "offerable_campaigns", pg.user(consent=None), 500) == []


def test_postgres_inlines_the_function(pg):
    """Вызов раскрывается в запрос: иначе выдача (по вызову на каждую
    MCC-категорию) читала бы все кампании столько же раз."""
    plan = "\n".join(
        row[0]
        for row in pg.rows(
            "EXPLAIN SELECT * FROM offerable_campaigns(%s, '5411', NULL, %s)", pg.user(), NOW
        )
    )
    assert "Function Scan" not in plan, plan
    assert "cashback_campaigns" in plan, plan


def test_downgrade_drops_only_the_reserve(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "033")
    run_alembic(fresh_dsn, "downgrade", "032")
    with psycopg2.connect(fresh_dsn) as conn:
        pg = Pg(conn)
        functions = {
            row[0]
            for row in pg.rows(
                "SELECT proname FROM pg_proc WHERE proname IN "
                "('offerable_campaigns', 'campaign_budget_reserved', 'eligible_campaigns')"
            )
        }
    assert functions == {"eligible_campaigns"}
    run_alembic(fresh_dsn, "upgrade", "head")
