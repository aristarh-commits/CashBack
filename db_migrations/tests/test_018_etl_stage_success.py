"""018: последний успех этапов ночного ETL.

* строки есть сразу после наката, со временем наката;
* upgrade → downgrade → upgrade возвращает схему 017.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def test_countdown_starts_with_the_migration(pg):
    rows = pg.rows(
        "SELECT stage, succeeded_at BETWEEN now() - interval '1 hour' AND now() "
        "FROM etl_stage_success ORDER BY stage"
    )
    # history — из миграции 026, personal_data — 031.
    stages = (
        "cleanup",
        "effect",
        "features",
        "history",
        "load",
        "personal_data",
        "popularity",
        "quarantine",
        "reconcile",
    )
    assert rows == [(stage, True) for stage in stages]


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

    run_alembic(fresh_dsn, "upgrade", "017")
    before = tables()
    run_alembic(fresh_dsn, "upgrade", "018")
    assert tables() - before == {"etl_stage_success"}
    run_alembic(fresh_dsn, "downgrade", "017")
    assert tables() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert "etl_stage_success" in tables()
