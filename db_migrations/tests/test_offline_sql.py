"""``alembic upgrade head --sql``: скрипт для DBA выполняется и даёт ту же схему.

Раньше команда падала на 007 (у JSONB нет литерального вида), 008 читал базу,
которой в этом режиме нет, а строка со сгенерированным паролем печаталась
посреди SQL.
"""
from __future__ import annotations

import re

import psycopg2
import pytest
from dbm_support import run_alembic

pytestmark = pytest.mark.integration

_COLUMNS = """
    SELECT table_name, column_name, data_type, is_nullable, column_default
      FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 1, 2
"""
_OBJECTS = """
    SELECT 'index', indexname::text FROM pg_indexes WHERE schemaname = 'public'
    UNION ALL
    SELECT 'function', p.oid::regprocedure::text FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'public'
       AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
    UNION ALL
    SELECT 'constraint', conname::text FROM pg_constraint c
      JOIN pg_namespace n ON n.oid = c.connamespace WHERE n.nspname = 'public'
    ORDER BY 1, 2
"""
_SEEDED = "SELECT role, permissions FROM role_permissions ORDER BY role"


def _fetch(dsn: str, *queries: str) -> list[list[tuple]]:
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            out = []
            for sql in queries:
                cur.execute(sql)
                out.append(cur.fetchall())
            return out
    finally:
        conn.close()


def test_offline_script_builds_the_same_database(fresh_dsn, head_dsn):
    script = run_alembic(fresh_dsn, "upgrade", "head", "--sql").stdout
    password = re.search(r"^-- bootstrap admin password: (\S+)$", script, re.MULTILINE)
    assert password, "сгенерированный пароль — комментарием в скрипте"

    conn = psycopg2.connect(fresh_dsn)
    conn.autocommit = True                     # BEGIN / COMMIT — в самом скрипте
    try:
        with conn.cursor() as cur:
            cur.execute(script)
    finally:
        conn.close()

    queries = (_COLUMNS, _OBJECTS, _SEEDED)
    assert _fetch(fresh_dsn, *queries) == _fetch(head_dsn, *queries)
    # bcrypt из скрипта соответствует напечатанному паролю.
    [[(valid, must_change)]] = _fetch(
        fresh_dsn,
        f"SELECT password_hash = crypt('{password.group(1)}', password_hash), "
        "must_change_password FROM admin_users")
    assert (valid, must_change) == (True, True)
