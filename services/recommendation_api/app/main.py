"""FastAPI entry-point for the Recommendation API."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import structlog
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from prometheus_fastapi_instrumentator import Instrumentator
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import health as health_router
from app.api import recommendations as recommendations_router
from app.bre.engine import BusinessRulesEngine
from app.candidate_gen import CandidateGenerator, watch
from app.config import Settings, get_settings
from app.connections import LazyClickHouse, ProducerConnector, clickhouse_factory
from app.feature_store import FeatureStoreClient
from app.model_registry import ModelWatcher, export_model_missing

log = structlog.get_logger("app.main")


# ---------------------------------------------------------------------------
# Middlewares
# ---------------------------------------------------------------------------
class RequestIDMiddleware(BaseHTTPMiddleware):
    HEADER = "X-Request-ID"

    async def dispatch(self, request, call_next):
        rid = request.headers.get(self.HEADER) or uuid.uuid4().hex[:16]
        request.state.request_id = rid
        response = await call_next(request)
        response.headers[self.HEADER] = rid
        return response


# ---------------------------------------------------------------------------
# Optional OpenTelemetry instrumentation — only wired when an endpoint is set.
# ---------------------------------------------------------------------------
def _maybe_install_otel(app: FastAPI, settings: Settings) -> None:
    if not settings.otel_endpoint:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({"service.name": settings.otel_service_name})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otel_endpoint))
        )
        trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app)
        log.info("otel_installed", endpoint=settings.otel_endpoint)
    except Exception as exc:  # noqa: BLE001
        log.warning("otel_setup_failed", error=str(exc))


# ---------------------------------------------------------------------------
# Lifespan — wire all clients on startup, shut them down cleanly.
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    # structlog does not look at the logging level: without this LOG_LEVEL is
    # ignored and the per-candidate debug lines are printed.
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping()[settings.log_level]
        )
    )
    log.info("starting", port=settings.api_port, mlflow=settings.mlflow_tracking_uri)

    # ---- Redis -------------------------------------------------------
    from redis.asyncio import Redis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError

    redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        # Один немедленный повтор: после рестарта Redis соединения пула мертвы,
        # и без него первый запрос каждого из них — ошибка (а паузы повторов по
        # умолчанию длиннее наших тайм-аутов). Тайм-ауты не повторяются.
        retry=Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
    )

    # ---- ClickHouse (sync client; called via to_thread in feature_store) ---
    # Подключается при первом обращении и повторяет попытки (B40): раньше
    # сервис, поднявшийся раньше ClickHouse, оставался без него навсегда.
    ch_client = LazyClickHouse(clickhouse_factory(settings))

    # ---- Postgres (async) -------------------------------------------
    db_engine = create_async_engine(
        settings.postgres_dsn,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )

    # ---- Feature store + BRE + candidate generator ------------------
    feature_store = FeatureStoreClient(
        redis_client=redis,
        ch_client=ch_client,
        timeout_ms=settings.feature_store_timeout_ms,
    )
    bre = BusinessRulesEngine()
    candidate_gen = CandidateGenerator()

    # ---- Model watcher (background poll) ----------------------------
    model_watcher = ModelWatcher(
        mlflow_uri=settings.mlflow_tracking_uri,
        model_name=settings.model_name,
        poll_interval_seconds=settings.model_poll_interval_seconds,
        holdout_enabled=settings.holdout_enabled,
        holdout_ratio=settings.holdout_ratio,
        holdout_salt=settings.holdout_salt,
    )
    await model_watcher.start()

    # ---- Popular categories (the ETL recounts them every night) and the
    #      metric of the alert that the working model is gone -----------
    stop_watching = asyncio.Event()

    async def _read_postgres() -> None:
        await candidate_gen.refresh_popular(db_engine)
        await export_model_missing(model_watcher, db_engine)

    async def _watch_postgres() -> None:
        # The first read is here and not in the start-up: the default order is
        # good enough to serve while Postgres is slow or down.
        await _read_postgres()
        await watch(
            _read_postgres, interval=settings.model_poll_interval_seconds, stop=stop_watching
        )

    watchers = [asyncio.create_task(_watch_postgres(), name="postgres-watcher")]

    # ---- SVD++ embeddings: latest finished run, then poll (B41) ------
    try:
        import mlflow
        from mlflow.tracking import MlflowClient

        mlflow.set_tracking_uri(settings.mlflow_tracking_uri)
        mc = MlflowClient()
        await candidate_gen.refresh(mc, settings.retrieval_experiment)
        if not candidate_gen.loaded:
            log.warning("candidate_gen_running_with_popular_fallback_only")
        watchers.append(
            asyncio.create_task(
                watch(
                    lambda: candidate_gen.refresh(mc, settings.retrieval_experiment),
                    interval=settings.model_poll_interval_seconds,
                    stop=stop_watching,
                ),
                name="retrieval-watcher",
            )
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("candidate_gen_init_failed", error=str(exc))

    # ---- Stash on app.state -----------------------------------------
    app.state.settings = settings
    app.state.redis = redis
    app.state.ch_client = ch_client
    app.state.db_engine = db_engine
    app.state.feature_store = feature_store
    app.state.candidate_gen = candidate_gen
    app.state.model_watcher = model_watcher
    app.state.bre = bre
    app.state.kafka_producer = None

    # ---- Kafka producer for recommendations.created events ----------
    # Нет Kafka при старте — подключаемся в фоне, пока не получится (B14).
    def _make_producer() -> Any:
        from aiokafka import AIOKafkaProducer

        return AIOKafkaProducer(
            bootstrap_servers=settings.kafka_bootstrap_servers,
            compression_type="zstd",
            linger_ms=20,
            acks=1,
        )

    producer_connector = ProducerConnector(
        _make_producer, lambda p: setattr(app.state, "kafka_producer", p)
    )
    await producer_connector.start()

    log.info("startup_complete", model_version=model_watcher.version)
    try:
        yield
    finally:
        log.info("shutting_down")
        await model_watcher.stop()
        stop_watching.set()
        for task in watchers:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await producer_connector.stop()
        try:
            await redis.aclose()
        except Exception:
            pass
        try:
            await db_engine.dispose()
        except Exception:
            pass
        try:
            ch_client.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# FastAPI factory
# ---------------------------------------------------------------------------
def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="Cashback Recommendation API",
        version="0.1.0",
        description="Two-tier (SVD++ retrieval → LightGBM ranking) "
        "personalised cashback recommendations.",
        lifespan=lifespan,
    )

    # B36: только явные origin из CORS_ORIGINS (по умолчанию ни одного —
    # rec_api вызывают сервисы, не браузер); "*" отвергает Settings.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=512)
    app.add_middleware(RequestIDMiddleware)

    Instrumentator().instrument(app).expose(app, endpoint="/metrics")
    _maybe_install_otel(app, settings)

    app.include_router(health_router.router)
    app.include_router(recommendations_router.router)

    @app.get("/", tags=["meta"])
    async def root(request: Request) -> dict[str, Any]:
        return {
            "service": "recommendation-api",
            "version": "0.1.0",
            "model_version": request.app.state.model_watcher.version,
            "request_id": request.state.request_id,
            "docs": "/docs",
            "metrics": "/metrics",
        }

    return app


app = create_app()
