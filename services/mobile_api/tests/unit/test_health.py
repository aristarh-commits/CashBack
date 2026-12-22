"""Readiness BFF: без recommendation_api и Redis — degraded, а не 503 (B40, B47)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from app.api import health

from tests.unit.fakes import build_app


@pytest.fixture()
async def probe(monkeypatch):
    built = build_app()
    built.upstream.breaker = SimpleNamespace(state="closed")
    built.app.state.http_client = None

    async def _probe(*down: str) -> httpx.Response:
        for name in ("postgres", "redis", "recommendation_api"):

            async def check(*_a, _name=name):
                if _name in down:
                    raise ConnectionError(_name)

            monkeypatch.setattr(health, f"_ping_{name}", check)
        built.app.state.kafka_producer = None if "kafka" in down else object()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=built.app), base_url="http://test"
        ) as client:
            return await client.get("/health/ready")

    return _probe


async def test_ready_when_everything_is_up(probe):
    body = (await probe()).json()
    assert body["status"] == "ready"
    assert body["checks"] == {
        "postgres": True,
        "redis": True,
        "kafka": True,
        "recommendation_api": True,
        "circuit_breaker": "closed",
    }


async def test_recommendation_api_outage_does_not_cascade(probe):
    r = await probe("recommendation_api", "redis", "kafka")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["degraded"] == ["kafka", "recommendation_api", "redis"]
    assert health.DEPENDENCY_UP.labels(component="recommendation_api")._value.get() == 0


async def test_postgres_is_hard(probe):
    assert (await probe("postgres")).status_code == 503
