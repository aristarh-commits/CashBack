"""027: популярность категорий и этап ночного ETL, который её считает."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def query(sql: str) -> list[tuple]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            return Pg(conn).rows(sql)
        finally:
            conn.close()

    def stages() -> set[str]:
        return {row[0] for row in query("SELECT stage FROM etl_stage_success")}

    def table_exists() -> bool:
        return query("SELECT to_regclass('category_popularity') IS NOT NULL")[0][0]

    run_alembic(fresh_dsn, "upgrade", "026")
    before = stages()
    assert "popularity" not in before and not table_exists()

    run_alembic(fresh_dsn, "upgrade", "027")
    assert stages() == before | {"popularity"}
    assert query("SELECT count(*) FROM category_popularity") == [(0,)]  # порядок — из кода

    run_alembic(fresh_dsn, "downgrade", "026")
    assert stages() == before and not table_exists()

    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("INSERT INTO category_popularity (mcc_code, buyers) VALUES ('5411', 3)")
        for bad in ("('5411', 1)", "('5812', 0)"):  # категория одна, пустых не бывает
            with pytest.raises(psycopg2.IntegrityError), conn, conn.cursor() as cur:
                cur.execute(f"INSERT INTO category_popularity (mcc_code, buyers) VALUES {bad}")
    finally:
        conn.close()
