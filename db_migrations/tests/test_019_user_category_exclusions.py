"""019: категории, от которых клиент отказался.

* одна строка на клиента и категорию; с клиентом удаляются и его отказы;
* отказ не меняет ``eligible_campaigns``: по ней начисляют и за офферы,
  принятые до отказа;
* upgrade → downgrade → upgrade возвращает схему 018.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

EXCLUDE = "INSERT INTO user_category_exclusions (user_id, mcc_code) VALUES (%s, %s)"


def test_one_row_per_customer_and_category(pg):
    user, other = pg.user(), pg.user()
    pg.rows(EXCLUDE, user, "5411")
    pg.rows(EXCLUDE, user, "5812")
    pg.rows(EXCLUDE, other, "5411")
    assert pg.error(EXCLUDE, user, "5411").pgcode == "23505"


def test_exclusions_belong_to_an_existing_customer_and_go_with_them(pg):
    assert pg.error(EXCLUDE, "00000000-0000-4000-8000-000000000000", "5411").pgcode == "23503"
    user = pg.user()
    pg.rows(EXCLUDE, user, "5411")
    pg.rows("DELETE FROM users WHERE user_id = %s", user)
    assert pg.value("SELECT count(*) FROM user_category_exclusions WHERE user_id = %s", user) == 0


def test_exclusion_does_not_take_the_campaign_away(pg):
    """Начисление спрашивает eligible_campaigns: принятый до отказа оффер платит."""
    user, campaign = pg.user(), pg.campaign()
    pg.rows(EXCLUDE, user, "5411")
    eligible = pg.rows(
        "SELECT campaign_id::text FROM eligible_campaigns(%s, '5411', 1000, %s)", user, NOW
    )
    assert (campaign,) in eligible


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def tables() -> set[str]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            return {
                name
                for (name,) in Pg(conn).rows(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
        finally:
            conn.close()

    run_alembic(fresh_dsn, "upgrade", "018")
    before = tables()
    run_alembic(fresh_dsn, "upgrade", "019")
    assert tables() - before == {"user_category_exclusions"}
    run_alembic(fresh_dsn, "downgrade", "018")
    assert tables() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert "user_category_exclusions" in tables()
