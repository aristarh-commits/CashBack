"""017: число записей в карантине ETL.

* вид — ключ: повторный отчёт обновляет строку, а не добавляет;
* отрицательного числа не бывает;
* upgrade → downgrade → upgrade возвращает схему 016.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

INSERT = "INSERT INTO etl_quarantine_open (kind, entries) VALUES (%s, %s)"


def test_one_row_per_kind(pg):
    pg.rows(INSERT, "rejected", 3)
    assert isinstance(pg.error(INSERT, "rejected", 4), psycopg2.errors.UniqueViolation)
    assert isinstance(pg.error(INSERT, "dead_letter", -1), psycopg2.errors.CheckViolation)
    assert pg.rows("SELECT kind, entries, updated_at <= now() FROM etl_quarantine_open") == [
        ("rejected", 3, True)
    ]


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

    run_alembic(fresh_dsn, "upgrade", "016")
    before = tables()
    run_alembic(fresh_dsn, "upgrade", "017")
    assert tables() - before == {"etl_quarantine_open"}
    run_alembic(fresh_dsn, "downgrade", "016")
    assert tables() == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert "etl_quarantine_open" in tables()
