"""Liveness + readiness for the Mobile BFF.

Only Postgres is a hard dependency. Without recommendation_api the BFF still
serves balance, history and responses to offers, so its outage (or a model
that is not trained yet) must not take the BFF out of rotation too (B47);
without Redis only accepting an offer and the inbox answer 503. Soft
failures are reported as ``status: degraded`` with HTTP 200 and in the
``dependency_up`` gauge (B40).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from prometheus_client import Gauge
from sqlalchemy import text

log = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

HARD = frozenset({"postgres"})

DEPENDENCY_UP = Gauge(
    "dependency_up", "Dependency state at the last readiness probe (1 — up)",
    ["component"])


@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


async def _ping_postgres(engine: Any) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _ping_redis(redis: Any) -> None:
    await redis.ping()


async def _ping_recommendation_api(http_client: httpx.AsyncClient,
                                   base_url: str) -> None:
    resp = await http_client.get(f"{base_url}/health/live", timeout=2.0)
    resp.raise_for_status()


async def _check(label: str, coro) -> tuple[str, bool]:
    try:
        await asyncio.wait_for(coro, timeout=2.0)
        return label, True
    except Exception as exc:  # noqa: BLE001
        log.warning("readiness_check_failed component=%s: %s", label, exc)
        return label, False


@router.get("/ready")
async def ready(request: Request) -> dict[str, Any]:
    state = request.app.state
    settings = state.settings

    pairs = await asyncio.gather(
        _check("postgres", _ping_postgres(state.db_engine)),
        _check("redis",    _ping_redis(state.redis)),
        _check("recommendation_api",
               _ping_recommendation_api(state.http_client,
                                        settings.recommendation_api_url)),
    )
    checks: dict[str, Any] = dict(pairs)
    checks["kafka"] = getattr(state, "kafka_producer", None) is not None
    for name, ok in checks.items():
        DEPENDENCY_UP.labels(component=name).set(ok)

    degraded = sorted(k for k, ok in checks.items() if not ok and k not in HARD)
    ready_ = all(checks[k] for k in HARD)
    checks["circuit_breaker"] = state.recommendation_client.breaker.state
    if ready_:
        return {"status": "degraded" if degraded else "ready",
                "checks": checks, "degraded": degraded}
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"status": "not_ready", "checks": checks},
    )
