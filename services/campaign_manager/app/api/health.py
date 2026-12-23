"""Liveness + readiness probes for the Campaign Manager.

Only Postgres is a hard dependency: without Redis the admin API works, only
session refresh, SSE tickets and publishing ML limits answer 503. A Redis
failure is ``status: degraded`` with HTTP 200 and ``dependency_up`` = 0.
ClickHouse is not checked: this service does not use it (B40).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from prometheus_client import Gauge
from sqlalchemy import text

log = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

HARD = frozenset({"postgres"})

DEPENDENCY_UP = Gauge(
    "dependency_up", "Dependency state at the last readiness probe (1 — up)", ["component"]
)


@router.get("/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


async def _check(label: str, coro) -> tuple[str, bool]:
    try:
        await asyncio.wait_for(coro, timeout=2.0)
        return label, True
    except Exception as exc:  # noqa: BLE001
        log.warning("readiness_check_failed component=%s: %s", label, exc)
        return label, False


async def _ping_postgres(engine: Any) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _ping_redis(redis: Any) -> None:
    await redis.ping()


@router.get("/ready")
async def ready(request: Request) -> dict[str, Any]:
    state = request.app.state
    pairs = await asyncio.gather(
        _check("postgres", _ping_postgres(state.db_engine)),
        _check("redis", _ping_redis(state.redis)),
    )
    checks = dict(pairs)
    for name, ok in checks.items():
        DEPENDENCY_UP.labels(component=name).set(ok)

    degraded = sorted(k for k, ok in checks.items() if not ok and k not in HARD)
    if all(checks[k] for k in HARD):
        return {
            "status": "degraded" if degraded else "ready",
            "checks": checks,
            "degraded": degraded,
        }
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"status": "not_ready", "checks": checks},
    )
