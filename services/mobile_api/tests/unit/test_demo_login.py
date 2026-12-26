"""Демонстрационный вход (api/demo.py): по умолчанию его нет.

Кого он пускает, решает SQL — tests/integration/test_customer_page.py.
"""

from __future__ import annotations

import httpx
import pytest

from tests.unit.fakes import build_app

ROUTES = [
    ("GET", "/v1/demo/customers", None),
    ("POST", "/v1/demo/login", {"external_id": "demo_00000000"}),
]


async def _call(method: str, path: str, body: dict | None):
    built = build_app()
    transport = httpx.ASGITransport(app=built.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, json=body), built


@pytest.fixture()
def demo_login(monkeypatch):
    from app.config import get_settings

    def switch(value: str | None):
        if value is None:
            monkeypatch.delenv("DEMO_LOGIN", raising=False)
        else:
            monkeypatch.setenv("DEMO_LOGIN", value)
        get_settings.cache_clear()

    yield switch
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.mark.parametrize("value", [None, "false"])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
async def test_no_demo_login_unless_it_is_switched_on(demo_login, value, method, path, body):
    demo_login(value)
    response, built = await _call(method, path, body)
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}  # как у несуществующего маршрута
    assert built.untouched()


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
async def test_demo_login_reads_only_demo_customers(demo_login, method, path, body):
    demo_login("true")
    _, built = await _call(method, path, body)
    ((sql, _),) = built.db.calls
    assert r"u.external_id LIKE 'demo\_%' AND u.anonymised_at IS NULL" in sql
