"""Инфраструктура интеграционных тестов: Postgres на alembic head и Redis.

Схема — НАСТОЯЩИЕ миграции db_migrations (B48): самописный DDL расходился с
ними и проверял не ту базу. ``MOBILE_IT_POSTGRES_DSN`` — сервер с правом
CREATEDB (иначе testcontainers); миграциям нужны alembic и psycopg2
(db_migrations/env.py).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

REPO = Path(__file__).resolve().parents[4]
MIGRATIONS = REPO / "db_migrations"


def _plain(dsn: str) -> str:
    return re.sub(r"^postgres(?:ql)?\+\w+://", "postgresql://", dsn)


@pytest.fixture(scope="module")
def pg_server():
    dsn = os.getenv("MOBILE_IT_POSTGRES_DSN")
    if dsn:
        yield _plain(dsn)
        return
    pytest.importorskip("testcontainers")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine") as pg:
        yield _plain(pg.get_connection_url())


@pytest.fixture(scope="module")
def pg_dsn(pg_server):
    """Свежая БД на alembic head (plain DSN)."""
    psycopg2 = pytest.importorskip("psycopg2")
    pytest.importorskip("alembic")
    name = f"mobile_it_{uuid.uuid4().hex[:12]}"
    admin = psycopg2.connect(pg_server)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
        dsn = urlunsplit(urlsplit(pg_server)._replace(path=f"/{name}"))
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("ADMIN_BOOTSTRAP_PASSWORD", "DEMO_USERS_PASSWORD")
        }
        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=MIGRATIONS,
            env={**env, "POSTGRES_DSN": dsn},
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        yield dsn
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


@pytest.fixture(scope="module")
def redis_url():
    pytest.importorskip("testcontainers")
    from testcontainers.redis import RedisContainer

    with RedisContainer("redis:7.2-alpine") as r:
        yield (f"redis://{r.get_container_host_ip()}" f":{r.get_exposed_port(6379)}/0")
