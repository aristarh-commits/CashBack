"""Postgres and Redis clients of the service and of its commands."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import create_async_engine

from app.config import Settings


def build_clients(settings: Settings) -> tuple[Any, Any]:
    """``(Postgres engine, Redis client)``."""
    db_engine = create_async_engine(
        settings.postgres_dsn,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        connect_args={"command_timeout": settings.postgres_command_timeout_s},
    )

    from redis.asyncio import Redis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
    from redis.exceptions import ConnectionError as RedisConnectionError

    redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=settings.redis_socket_timeout_s,
        socket_connect_timeout=settings.redis_socket_timeout_s,
        # Соединения пула мертвы после рестарта Redis — один повтор без паузы.
        retry=Retry(NoBackoff(), 1, supported_errors=(RedisConnectionError,)),
    )
    return db_engine, redis
