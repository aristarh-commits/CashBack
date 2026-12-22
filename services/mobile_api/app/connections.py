"""Self-healing Kafka producer connection (B14, B40).

The producer used to be started once, in the lifespan: a service that
started before Kafka kept ``None`` until someone restarted it, and
``offer.accepted`` was never published. Same class as in recommendation_api
(the services share no package).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

PRODUCER_MIN_DELAY = 1.0
PRODUCER_MAX_DELAY = 30.0
PRODUCER_STARTUP_WAIT = 5.0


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
