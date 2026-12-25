"""Liveness + readiness probes.

Readiness fails only on what the service cannot answer without (``HARD``):
a pod taken out of rotation because a *shared* soft dependency is down helps
nobody — every replica goes at once (B40, B47). Without ClickHouse, features
come from Redis or the user is served as a cold start; without MLflow the
loaded model keeps serving; without Kafka only the notification event is
lost. These are reported as ``status: degraded`` with HTTP 200 and in the
``dependency_up`` gauge.

The model is hard too, except on the very first launch: it learns from the
customers' answers, so the first offers have to go out without one
(``ModelWatcher.no_model_yet``).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from prometheus_client import Gauge

log = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

# Redis is hard: R3/R4 claim every shown offer in it.
HARD = frozenset({"postgres", "redis", "model_loaded"})

DEPENDENCY_UP = Gauge(
    "dependency_up", "Dependency state at the last readiness probe (1 — up)", ["component"]
)


@router.get("/live")
async def live() -> dict[str, str]:
    """Trivial liveness — process is up."""
    return {"status": "ok"}


# ---------------------------------------------------------------------------
async def _check(label: str, coro) -> tuple[str, bool]:
    try:
        await asyncio.wait_for(coro, timeout=2.0)
        return label, True
    except Exception as exc:  # noqa: BLE001
        log.warning("readiness_check_failed component=%s: %s", label, exc)
        return label, False


async def _check_postgres(engine: Any) -> None:
    from sqlalchemy import text

    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _check_redis(redis_client: Any) -> None:
    await redis_client.ping()


async def _check_clickhouse(ch_client: Any) -> None:
    await asyncio.to_thread(ch_client.command, "SELECT 1")


async def _check_mlflow(mlflow_uri: str) -> None:
    import httpx

    async with httpx.AsyncClient(timeout=2.0) as client:
        resp = await client.get(f"{mlflow_uri.rstrip('/')}/health")
        resp.raise_for_status()


# ---------------------------------------------------------------------------
@router.get("/ready")
async def ready(request: Request) -> dict[str, Any]:
    """503 only when a hard dependency is down; soft ones → ``degraded``."""
    state = request.app.state
    settings = state.settings

    pairs = await asyncio.gather(
        _check("postgres", _check_postgres(state.db_engine)),
        _check("redis", _check_redis(state.redis)),
        _check("clickhouse", _check_clickhouse(state.ch_client)),
        _check("mlflow", _check_mlflow(settings.mlflow_tracking_uri)),
    )
    checks = dict(pairs)
    checks["model_loaded"] = bool(state.model_watcher.loaded)
    checks["kafka"] = getattr(state, "kafka_producer", None) is not None
    for name, ok in checks.items():
        DEPENDENCY_UP.labels(component=name).set(ok)

    hard = HARD - {"model_loaded"} if state.model_watcher.no_model_yet else HARD
    degraded = sorted(k for k, ok in checks.items() if not ok and k not in hard)
    if all(checks[k] for k in hard):
        return {
            "status": "degraded" if degraded else "ready",
            "checks": checks,
            "degraded": degraded,
            "model_version": state.model_watcher.version,
        }

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "status": "not_ready",
            "checks": checks,
            "model_version": state.model_watcher.version,
        },
    )
