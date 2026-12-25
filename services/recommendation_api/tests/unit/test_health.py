"""Readiness: 503 только без жёсткой зависимости (B40)."""

from __future__ import annotations

import pytest
from app.api import health


@pytest.fixture()
def probe(rec_app, monkeypatch):
    """GET /health/ready при заданном наборе упавших компонентов."""

    async def _probe(*down: str):
        for name in ("postgres", "redis", "clickhouse", "mlflow"):

            async def check(*_a, _name=name):
                if _name in down:
                    raise ConnectionError(_name)

            monkeypatch.setattr(health, f"_check_{name}", check)
        rec_app.app.state.ch_client = object()
        rec_app.app.state.model_watcher.loaded = not {"model", "no model yet"} & {*down}
        rec_app.app.state.model_watcher.no_model_yet = "no model yet" in down
        if "kafka" in down:
            rec_app.app.state.kafka_producer = None
        return await rec_app.client.get("/health/ready")

    return _probe


async def test_ready_when_everything_is_up(probe):
    r = await probe()
    assert r.status_code == 200
    assert r.json()["status"] == "ready"
    assert r.json()["degraded"] == []


async def test_soft_dependencies_only_degrade(probe):
    r = await probe("clickhouse", "mlflow", "kafka")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "degraded"
    assert body["degraded"] == ["clickhouse", "kafka", "mlflow"]
    gauge = health.DEPENDENCY_UP
    assert gauge.labels(component="clickhouse")._value.get() == 0
    assert gauge.labels(component="postgres")._value.get() == 1


@pytest.mark.parametrize("down", ["postgres", "redis", "model"])
async def test_hard_dependency_makes_it_not_ready(probe, down):
    assert (await probe(down)).status_code == 503


async def test_first_launch_is_ready_without_a_model(probe):
    """Иначе первой модели не на чем учиться: ответов клиентов ещё нет."""
    r = await probe("no model yet")
    assert r.status_code == 200
    assert (r.json()["status"], r.json()["degraded"]) == ("degraded", ["model_loaded"])
    assert health.DEPENDENCY_UP.labels(component="model_loaded")._value.get() == 0
    assert (await probe("no model yet", "postgres")).status_code == 503
