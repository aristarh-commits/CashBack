"""Self-healing connections to the soft dependencies (B14, B40).

ClickHouse and Kafka used to be connected once, in the lifespan: a service
that started before them kept ``None`` until someone restarted it — no
feature fallback, no ``recommendations.created`` — and said so in a single
startup warning.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

CH_CONNECT_TIMEOUT_S = 2
CH_READ_TIMEOUT_S = 5
CH_RETRY_SECONDS = 5.0

PRODUCER_MIN_DELAY = 1.0
PRODUCER_MAX_DELAY = 30.0
PRODUCER_STARTUP_WAIT = 5.0


class ClickHouseUnavailable(RuntimeError):
    """No connection right now; the next attempt is not due yet."""


def clickhouse_factory(settings: Any) -> Callable[[], Any]:
    def _connect() -> Any:
        import clickhouse_connect
        from clickhouse_connect import common

        # One client serves many threads (feature_store → to_thread). With
        # the default auto-generated session id, ClickHouse rejects parallel
        # queries of one session: SESSION_IS_LOCKED.
        common.set_setting("autogenerate_session_id", False)
        return clickhouse_connect.get_client(
            host=settings.clickhouse_host,
            port=settings.clickhouse_http_port,
            username=settings.clickhouse_user,
            password=settings.clickhouse_password,
            database=settings.clickhouse_db,
            secure=settings.clickhouse_secure,
            ca_cert=settings.tls_ca_file or None,
            connect_timeout=CH_CONNECT_TIMEOUT_S,
            send_receive_timeout=CH_READ_TIMEOUT_S,
        )

    return _connect


class LazyClickHouse:
    """``query``/``command`` of a client that is connected on first use.

    Blocking, call from a worker thread. While ClickHouse is down, one thread
    at a time tries to connect, at most once in ``retry_seconds``; the others
    fail at once instead of filling the thread pool with hanging connects.
    An established client reconnects by itself (HTTP, no session).
    """

    def __init__(
        self, factory: Callable[[], Any], *, retry_seconds: float = CH_RETRY_SECONDS
    ) -> None:
        self._factory = factory
        self._retry = retry_seconds
        self._client: Any | None = None
        self._next_try = 0.0
        self._lock = threading.Lock()

    def _get(self) -> Any:
        client = self._client
        if client is not None:
            return client
        if not self._lock.acquire(blocking=False):
            raise ClickHouseUnavailable("connection attempt in progress")
        try:
            if self._client is None:
                if time.monotonic() < self._next_try:
                    raise ClickHouseUnavailable("not connected, retry is not due yet")
                try:
                    self._client = self._factory()
                except Exception:
                    self._next_try = time.monotonic() + self._retry
                    raise
                log.info("clickhouse_connected")
            return self._client
        finally:
            self._lock.release()

    def query(self, *args: Any, **kwargs: Any) -> Any:
        return self._get().query(*args, **kwargs)

    def command(self, *args: Any, **kwargs: Any) -> Any:
        return self._get().command(*args, **kwargs)

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            client.close()


class ProducerConnector:
    """Keeps trying to start a Kafka producer until it succeeds.

    Only the first connection needs this: a started ``AIOKafkaProducer``
    survives broker restarts by itself. ``on_ready`` receives the producer.
    """

    def __init__(
        self,
        factory: Callable[[], Any],
        on_ready: Callable[[Any], None],
        *,
        min_delay: float = PRODUCER_MIN_DELAY,
        max_delay: float = PRODUCER_MAX_DELAY,
    ) -> None:
        self._factory = factory
        self._on_ready = on_ready
        self._min_delay = min_delay
        self._max_delay = max_delay
        self._producer: Any | None = None
        self._task: asyncio.Task | None = None

    async def start(self, *, wait: float = PRODUCER_STARTUP_WAIT) -> None:
        """Connect in the background; give the first attempt ``wait`` seconds,
        so that with Kafka up the service starts with the producer ready."""
        self._task = asyncio.create_task(self._run(), name="kafka-producer-connect")
        await asyncio.wait({self._task}, timeout=wait)

    async def _run(self) -> None:
        delay = self._min_delay
        while True:
            producer: Any | None = None
            try:
                producer = self._factory()
                await producer.start()
            except BaseException as exc:  # отмена — тоже: не оставить клиент открытым
                if producer is not None:
                    with contextlib.suppress(Exception):
                        await producer.stop()
                if not isinstance(exc, Exception):
                    raise
                log.warning("kafka_producer_connect_failed retry_in=%.0fs: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, self._max_delay)
                continue
            self._producer = producer
            self._on_ready(producer)
            log.info("kafka_producer_started")
            return

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self._producer is not None:
            with contextlib.suppress(Exception):
                await self._producer.stop()
