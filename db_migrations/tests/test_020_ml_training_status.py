"""020: последнее обучение модели.

* строка есть сразу после наката, со временем наката и без исхода;
* upgrade → downgrade → upgrade возвращает схему 019.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def test_countdown_starts_with_the_migration(pg):
    assert pg.rows(
        "SELECT model, trained_at BETWEEN now() - interval '1 hour' AND now(), outcome, rejected "
        "FROM ml_training_status"
    ) == [("cashback_lgbm_ranker", True, None, False)]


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

    run_alembic(fresh_dsn, "upgrade", "019")
    before = tables()
    run_alembic(fresh_dsn, "upgrade", "020")
    assert tables() - before == {"ml_training_status"}
    run_alembic(fresh_dsn, "downgrade", "019")
    assert tables() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert "ml_training_status" in tables()
