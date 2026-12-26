"""Общие фикстуры интеграционных тестов campaign_manager на настоящем Postgres.

Сервер — ``CM_IT_POSTGRES_DSN`` (DSN с правом CREATEDB, например
``postgresql://cashback:cashback@127.0.0.1:5432/postgres``) или одноразовый
testcontainers-Postgres; каждый тест получает свою свежую БД (``db_dsn``).
``stack`` — эта БД на схеме alembic head и настоящее приложение
(``create_app``) через ASGI под bootstrap-админом.
"""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace

import pytest

# Settings без секретов не создаются (B19), а app.main строит приложение при
# импорте; CI экспортирует свои случайные ключи на прогон.
os.environ.setdefault("JWT_SECRET", "integration-test-jwt-secret-0123456789abcdef")
os.environ.setdefault("SERVICE_JWT_SECRET", "integration-test-service-secret-0123456789abcdef")
# Одноразовый код при входе проверяет test_login_code.
os.environ.setdefault("LOGIN_CODE_REQUIRED", "false")

BOOTSTRAP_PASSWORD = "Bootstrap-chosen-42"
EMPLOYEE_PASSWORD = "Employee-chosen-42"


@pytest.fixture(scope="module")
def server_dsn():
    psycopg2 = pytest.importorskip("psycopg2")
    del psycopg2
    dsn = os.environ.get("CM_IT_POSTGRES_DSN")
    if dsn:
        yield dsn
        return
    pytest.importorskip("testcontainers")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine") as pg:
        yield pg.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")


@pytest.fixture
def db_dsn(server_dsn):
    import psycopg2

    name = f"cm_auth_mig_{uuid.uuid4().hex[:8]}"
    admin = psycopg2.connect(server_dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    base = server_dsn.rsplit("/", 1)[0]
    try:
        yield f"{base}/{name}"
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


@pytest.fixture
async def stack(db_dsn):
    import httpx
    from app.db import make_engine, make_sessionmaker
    from app.events import EventBroker
    from app.main import create_app

    from tests.integration.test_auth_migrations import _alembic
    from tests.unit.fakes import FakeRedis

    _alembic(db_dsn, "upgrade", "head", password=BOOTSTRAP_PASSWORD)
    engine = make_engine(db_dsn.replace("postgresql://", "postgresql+asyncpg://", 1))
    app = create_app()
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.redis = FakeRedis()
    app.state.event_broker = EventBroker()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://cm"
        ) as client:
            r = await client.post(
                "/auth/login", json={"email": "admin@bank.ru", "password": BOOTSTRAP_PASSWORD}
            )
            assert r.status_code == 200, r.text
            client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
            yield SimpleNamespace(client=client, engine=engine, app=app)
    finally:
        await engine.dispose()


@pytest.fixture
def employee(stack):
    """``await employee("m@bank.ru", "MARKETER")`` → заголовок нового сотрудника,
    который уже сменил временный пароль."""

    async def _employee(email: str = "second@bank.ru", role: str = "MARKETER") -> dict[str, str]:
        temporary = "Temporary-pass-42"
        r = await stack.client.post(
            "/auth/users",
            json={
                "email": email,
                "password": temporary,
                "full_name": f"{role} {email}",
                "role": role,
            },
        )
        assert r.status_code == 201, r.text
        r = await stack.client.post("/auth/login", json={"email": email, "password": temporary})
        r = await stack.client.post(
            "/auth/change-password",
            headers={"Authorization": f"Bearer {r.json()['access_token']}"},
            json={"current_password": temporary, "new_password": EMPLOYEE_PASSWORD},
        )
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return _employee


@pytest.fixture
def launch(stack, employee):
    """``await launch(cid)`` — черновик администратора запускает второй сотрудник;
    возвращает ответ ``POST …/approve``."""
    approver: dict[str, str] = {}

    async def _launch(campaign_id) -> dict:
        if not approver:
            approver.update(await employee("approver@bank.ru"))
        r = await stack.client.post(f"/campaigns/{campaign_id}/submit")
        assert r.status_code == 200, r.text
        r = await stack.client.post(
            f"/campaigns/{campaign_id}/approve",
            headers=approver,
            json={"submitted_at": r.json()["launch"]["submitted_at"]},
        )
        assert r.status_code == 200, r.text
        return r.json()

    return _launch
