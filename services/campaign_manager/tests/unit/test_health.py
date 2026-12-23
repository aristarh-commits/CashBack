"""Readiness: жёсткая зависимость — только Postgres (B40)."""

from __future__ import annotations

import pytest
from app.api import health


@pytest.fixture()
def probe(app, client, monkeypatch):
    app.state.db_engine = object()

    def _probe(*down: str):
        for name in ("postgres", "redis"):

            async def check(*_a, _name=name):
                if _name in down:
                    raise ConnectionError(_name)

            monkeypatch.setattr(health, f"_ping_{name}", check)
        return client.get("/health/ready")

    return _probe


def test_ready_does_not_ask_clickhouse(probe):
    """Сервис им не пользуется, но из-за клиента, созданного один раз при
    старте, /health/ready навсегда отвечал 503."""
    r = probe()
    assert r.status_code == 200
    assert r.json() == {
        "status": "ready",
        "degraded": [],
        "checks": {"postgres": True, "redis": True},
    }


def test_redis_outage_is_degraded(probe):
    r = probe("redis")
    assert (r.status_code, r.json()["status"]) == (200, "degraded")
    assert health.DEPENDENCY_UP.labels(component="redis")._value.get() == 0


def test_postgres_outage_is_not_ready(probe):
    assert probe("postgres").status_code == 503
