"""OutboxRelay — publishes ``event_outbox`` (migration 012) to Kafka.

AccrualEngine writes ``cashback.accrued`` in the accrual transaction; this
loop delivers it. A crash or a Kafka outage after the commit delays the event
instead of losing it.

* One pass = one Postgres transaction: take the oldest rows
  (``FOR UPDATE SKIP LOCKED`` — replicas do not wait for or repeat each
  other), send them, wait for the broker's acknowledgement (``acks=all``),
  delete the acknowledged rows, commit.
* **At least once**: a crash between the acknowledgement and the commit sends
  the event again. Consumers deduplicate by ``accrual_id``.
* Order: oldest first, but with several replicas (or after a partial failure)
  two events of one user may swap. Every event stands on its own.
* The engine wakes the loop after each accrual; the poll picks up what a
  crashed replica left behind.
* A failure (Kafka or Postgres down) ends the run; the supervisor in
  ``app.main`` restarts it with backoff and a new producer. Accruals go on
  meanwhile — the queue is visible in ``outbox_pending_events`` and
  ``outbox_oldest_event_age_seconds``.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import structlog
from aiokafka import AIOKafkaProducer
from prometheus_client import Counter, Gauge
from sqlalchemy import text

log = structlog.get_logger("outbox")


PUBLISHED = Counter(
    "outbox_published_total", "Outbox events acknowledged by Kafka and deleted", ["topic"]
)
FAILURES = Counter("outbox_publish_failures_total", "Outbox events Kafka did not acknowledge")
PENDING = Gauge("outbox_pending_events", "Committed events not published yet")
OLDEST_AGE = Gauge(
    "outbox_oldest_event_age_seconds", "Age of the oldest event not published yet (0 — none)"
)

_TAKE_SQL = text(
    """
    SELECT event_id, topic, event_key, payload::text AS payload
      FROM event_outbox
     ORDER BY event_id
     LIMIT :limit
       FOR UPDATE SKIP LOCKED
    """
)
_DELETE_SQL = text("DELETE FROM event_outbox WHERE event_id = ANY(:ids)")
_BACKLOG_SQL = text(
    """
    SELECT count(*) AS pending,
           COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0) AS oldest_age
      FROM event_outbox
    """
)


class OutboxRelay:
    def __init__(self, settings: Any, db_engine: Any, *, producer: Any = None) -> None:
        self._settings = settings
        self._db = db_engine
        # Injected (tests) or created on every run and closed with it.
        self._producer = producer
        self._owns_producer = producer is None
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()

    def notify(self) -> None:
        """An event was committed: publish it now, not at the next poll."""
        self._wake.set()

    async def stop(self) -> None:
        """Shutdown: the loop does not restart. Unsent events stay in Postgres."""
        self._stop.set()
        self._wake.set()

    # ------------------------------------------------------------------
    async def _start(self) -> None:
        if self._producer is None:
            producer = AIOKafkaProducer(
                bootstrap_servers=self._settings.kafka_bootstrap_servers,
                compression_type="zstd",
                acks="all",
            )
            try:
                await producer.start()
            except BaseException:
                with contextlib.suppress(Exception):
                    await producer.stop()
                raise
            self._producer = producer

    async def _close(self) -> None:
        if self._owns_producer and self._producer is not None:
            producer, self._producer = self._producer, None
            with contextlib.suppress(Exception):
                await producer.stop()

    async def _send(self, row: Any) -> None:
        # send() waits for the topic metadata, the future — for the ack.
        future = await self._producer.send(
            row.topic, key=row.event_key.encode("utf-8"), value=row.payload.encode("utf-8")
        )
        # shield: giving up on the wait must not cancel aiokafka's own future.
        await asyncio.shield(future)

    async def publish_batch(self) -> int:
        """One pass → rows taken. Raises if some were not acknowledged — after
        the acknowledged ones have been deleted and committed."""
        failed: BaseException | None = None
        async with self._db.begin() as conn:
            rows = (
                await conn.execute(_TAKE_SQL, {"limit": self._settings.outbox_batch_size})
            ).all()
            if not rows:
                return 0
            sends = [asyncio.ensure_future(self._send(row)) for row in rows]
            try:
                # The rows stay locked while we wait, so the wait is bounded.
                await asyncio.wait(sends, timeout=self._settings.outbox_send_timeout_s)
            finally:
                for send in sends:
                    send.cancel()  # no-op for the finished ones
                results = await asyncio.gather(*sends, return_exceptions=True)
            sent = []
            for row, result in zip(rows, results, strict=True):
                if isinstance(result, BaseException):
                    FAILURES.inc()
                    failed = failed or (
                        TimeoutError("Kafka did not acknowledge the event in time")
                        if isinstance(result, asyncio.CancelledError)
                        else result
                    )
                else:
                    sent.append(row)
            if sent:
                await conn.execute(_DELETE_SQL, {"ids": [row.event_id for row in sent]})
        for row in sent:
            PUBLISHED.labels(topic=row.topic).inc()
        if failed is not None:
            raise failed
        return len(rows)

    async def _export_backlog(self) -> None:
        async with self._db.connect() as conn:
            row = (await conn.execute(_BACKLOG_SQL)).one()
        PENDING.set(row.pending)
        OLDEST_AGE.set(float(row.oldest_age))

    # ------------------------------------------------------------------
    async def run(self) -> None:
        try:
            # Before the producer: with Kafka down the backlog is still seen.
            await self._export_backlog()
            await self._start()
            log.info("outbox_relay_started")
            while not self._stop.is_set():
                # Cleared before the read: an event committed after it wakes
                # the next pass.
                self._wake.clear()
                while await self.publish_batch() and not self._stop.is_set():
                    pass
                await self._export_backlog()
                if self._stop.is_set():
                    return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wake.wait(), timeout=self._settings.outbox_poll_interval_s
                    )
        finally:
            await self._close()
