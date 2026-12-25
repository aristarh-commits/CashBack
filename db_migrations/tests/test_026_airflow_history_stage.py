"""026: очистка истории Airflow — ещё один этап ночного ETL.

* отсчёт алерта начинается с наката, как у остальных этапов (018);
* уже поставленную отметку миграция не трогает, откат убирает строку.
"""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def stages() -> dict[str, bool]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            return dict(
                Pg(conn).rows(
                    "SELECT stage, succeeded_at > now() - interval '1 hour' FROM etl_stage_success"
                )
            )
        finally:
            conn.close()

    run_alembic(fresh_dsn, "upgrade", "025")
    before = stages()
    assert "history" not in before
    run_alembic(fresh_dsn, "upgrade", "026")
    assert stages() == before | {"history": True}
    run_alembic(fresh_dsn, "downgrade", "025")
    assert stages() == before

    # Новый ETL выкатили раньше миграции: строка уже есть.
    conn = psycopg2.connect(fresh_dsn)
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO etl_stage_success VALUES ('history', now() - interval '3 hours')")
    conn.close()
    run_alembic(fresh_dsn, "upgrade", "head")
    assert stages()["history"] is False
