"""Purchases and refunds the listener set aside in the DLQ: show, process again, close.

    python -m app.dlq list
    python -m app.dlq replay ID [ID ...] --by NAME
    python -m app.dlq replay --all --by NAME
    python -m app.dlq close ID [ID ...] --reason TEXT --by NAME

ID is ``partition:offset`` in the DLQ topic, as ``list`` prints it.

``replay`` runs the message through the same code as the listener does, so the
rules, the locks and "one purchase is paid once" are the same. It helps once
the cause is gone: a schema registered again, a bug fixed. A message that is
bad in itself fails again and stays; ``close`` puts it away with a reason
(the source has to send a corrected purchase).

Nothing is deleted from the topic: what has been dealt with is remembered in
Postgres (``dead_letters_closed``, migration 014).

Exit code: 0 — everything asked for is done, 1 — something is not.

The admin panel does the same on the page "Операции" (app/operations.py); its
journal shows what was done here too, and by whom (app/journal.py). The page cannot read Kafka, so ``DeadLetterCopier``, a loop of the service, copies the
topic to Postgres (``dead_letters``, migration 023).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
from datetime import UTC, datetime
from typing import Any, Optional, Sequence

import structlog
from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from sqlalchemy import text

from app import journal
from app.accrual.engine import AccrualEngine
from app.clients import build_clients
from app.config import Settings, get_settings
from app.listener import (
    REFUND_FIELDS,
    REQUIRED_FIELDS,
    PermanentMessageError,
    TransactionListener,
    is_outage,
)

log = structlog.get_logger("dlq")

# No record for this long although the end is not reached: the broker is gone.
READ_STALL_S = 30.0

_CLOSED_SQL = text(
    "SELECT partition_id, message_offset, message_at FROM dead_letters_closed WHERE topic = :topic"
)
_CLOSE_SQL = text(
    """
    INSERT INTO dead_letters_closed
           (topic, partition_id, message_offset, message_at, outcome, reason)
    VALUES (:topic, :partition, :offset, :message_at, :outcome, :reason)
    ON CONFLICT DO NOTHING
    """
)

_COPY_SQL = text(
    """
    INSERT INTO dead_letters
           (topic, partition_id, message_offset, message_at, source_topic, source, error,
            event, value)
    VALUES (:topic, :partition, :offset, :message_at, :source_topic, :source, :error,
            CAST(:event AS jsonb), :value)
    ON CONFLICT DO NOTHING
    """
)


def _id(record: Any) -> str:
    return f"{record.partition}:{record.offset}"


def _message_at(record: Any) -> datetime:
    return datetime.fromtimestamp(record.timestamp / 1000, UTC)


def _headers(record: Any) -> dict[str, str]:
    return {key: (value or b"").decode("utf-8", "replace") for key, value in record.headers}


def _source(headers: dict[str, str]) -> str:
    """Where the message came from: ``topic[partition]@offset``."""
    return "{}[{}]@{}".format(
        *(headers.get(f"dlq.source.{part}", "?") for part in ("topic", "partition", "offset"))
    )


def _error(headers: dict[str, str]) -> str:
    return headers.get("dlq.error", "причина не записана")


def _shown_fields(event: dict) -> tuple[str, ...]:
    return REFUND_FIELDS if "refund_id" in event else REQUIRED_FIELDS


def letter_id(record: Any) -> str:
    """The message's name on the page and in the journal, as in
    ``dead_letters_open``: an offset alone is reused if the topic is recreated."""
    return f"{_id(record)}@{record.timestamp}"


async def read_topic(settings: Settings) -> list[Any]:
    """Every record of the DLQ topic, oldest first; no topic — no dead letters."""
    topic = settings.dlq_topic
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.kafka_bootstrap_servers)
    await admin.start()
    try:
        # Asking for one topic by name could make the broker create it.
        if topic not in await admin.list_topics():
            return []
        [description] = await admin.describe_topics([topic])
    finally:
        await admin.close()
    partitions = [TopicPartition(topic, p["partition"]) for p in description["partitions"]]

    records: list[Any] = []
    # No group: reading leaves no trace and takes nothing from the listener.
    consumer = AIOKafkaConsumer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=None,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )
    await consumer.start()
    try:
        consumer.assign(partitions)
        await consumer.seek_to_beginning(*partitions)
        end = await consumer.end_offsets(partitions)
        progress = time.monotonic()
        while [tp for tp in partitions if await consumer.position(tp) < end[tp]]:
            batch = await consumer.getmany(timeout_ms=500)
            if batch:
                progress = time.monotonic()
            elif time.monotonic() - progress > READ_STALL_S:
                raise TimeoutError(f"{topic}: no records for {READ_STALL_S:.0f} s")
            for tp, messages in batch.items():
                records += [m for m in messages if m.offset < end[tp]]
    finally:
        await consumer.stop()
    return sorted(records, key=lambda r: (r.timestamp, r.partition, r.offset))


class DeadLetters:
    def __init__(self, settings: Settings, db_engine: Any, listener: TransactionListener) -> None:
        self._topic = settings.dlq_topic
        self._db = db_engine
        self._listener = listener

    async def open(self, records: Sequence[Any]) -> list[Any]:
        """``records`` nobody has dealt with yet."""
        async with self._db.connect() as conn:
            rows = (await conn.execute(_CLOSED_SQL, {"topic": self._topic})).all()
        closed = {tuple(row) for row in rows}
        return [r for r in records if (r.partition, r.offset, _message_at(r)) not in closed]

    async def retry(self, record: Any, by: Optional[str] = None) -> str:
        """Process the message again → outcome; whatever it raises, it stays open.
        ``by`` — a command does it: the journal has no row about it yet."""
        source_topic = _headers(record).get("dlq.source.topic", "")
        outcome = await self._listener.process(source_topic, record.value)
        await self._close(record, outcome, by=by)
        return outcome

    async def _write(self, conn: Any, record: Any, action: str, by: str, **result: Any) -> None:
        target = letter_id(record)
        await journal.write(
            conn, object="dead_letter", action=action, target=target, by=by, **result
        )

    async def _close(
        self, record: Any, outcome: str, reason: Optional[str] = None, by: Optional[str] = None
    ) -> None:
        async with self._db.begin() as conn:
            await conn.execute(
                _CLOSE_SQL,
                {
                    "topic": self._topic,
                    "partition": record.partition,
                    "offset": record.offset,
                    "message_at": _message_at(record),
                    "outcome": outcome,
                    "reason": reason,
                },
            )
            if by is None:
                return
            if reason is None:
                done = f"обработано: {journal.explain(outcome)}"
                await self._write(conn, record, "retry", by, status=journal.DONE, result=done)
            else:
                await self._write(
                    conn, record, "close", by, status=journal.DONE, result="закрыто", reason=reason
                )

    async def _failed(self, record: Any, by: str, error: str) -> None:
        async with self._db.begin() as conn:
            await self._write(
                conn,
                record,
                "retry",
                by,
                status=journal.FAILED,
                result=f"не обработано снова: {error}",
            )

    # ------------------------------------------------------------------
    async def show(self, records: Sequence[Any]) -> int:
        readable = True
        for record in records:
            headers = _headers(record)
            at = _message_at(record)
            print(f"{_id(record)}  {at:%Y-%m-%d %H:%M:%S%z}  {_source(headers)}")
            print(f"    {_error(headers)}")
            if not readable:
                continue
            try:
                event = await self._listener.decode(record.value)
            except PermanentMessageError:
                continue  # the error above says why
            except Exception as exc:  # noqa: BLE001 — Schema Registry down: show the rest
                readable = False
                print(f"    содержимое не прочитать: {type(exc).__name__}: {exc}")
                continue
            print("    " + "  ".join(f"{name}={event.get(name)}" for name in _shown_fields(event)))
        print(f"Отложенных сообщений: {len(records)}")
        return 0

    def _choose(self, records: Sequence[Any], wanted: Sequence[str]) -> tuple[list[Any], int]:
        """Chosen records and how many ids are not among ``records``."""
        by_id = {_id(record): record for record in records}
        chosen, unknown = [], 0
        for message_id in dict.fromkeys(wanted):
            if message_id in by_id:
                chosen.append(by_id[message_id])
            else:
                unknown += 1
                print(f"{message_id}: нет среди отложенных (разобрано или не было)")
        return chosen, unknown

    async def replay(self, records: Sequence[Any], wanted: Optional[Sequence[str]], by: str) -> int:
        """``wanted=None`` — every open message."""
        chosen, failed = (records, 0) if wanted is None else self._choose(records, wanted)
        done = 0
        for record in chosen:
            try:
                outcome = await self.retry(record, by)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"{_id(record)}: не обработано — {type(exc).__name__}: {exc}")
                if is_outage(exc):
                    # About a dependency, not the message: the next would fail too.
                    print("Похоже на временный сбой, остальные не трогаю. Повторите позже.")
                    break
                await self._failed(record, by, f"{type(exc).__name__}: {exc}")
                continue
            done += 1
            print(f"{_id(record)}: обработано — {outcome}")
        print(f"Обработано: {done}, осталось отложенных: {len(records) - done}")
        return 1 if failed else 0

    async def close(
        self, records: Sequence[Any], wanted: Sequence[str], reason: str, by: str
    ) -> int:
        chosen, unknown = self._choose(records, wanted)
        for record in chosen:
            await self._close(record, "dismissed", reason, by)
            print(f"{_id(record)}: закрыто")
        print(f"Закрыто: {len(chosen)}, осталось отложенных: {len(records) - len(chosen)}")
        return 1 if unknown else 0


class DeadLetterCopier:
    """Loop of the service: DLQ topic → ``dead_letters``.

    At least once: the offsets are committed after the rows are, and a record
    read twice is copied once. The topic stays the original — if the group's
    offsets are lost, the copy is made again from the beginning.
    """

    BATCH = 100

    def __init__(self, settings: Settings, db_engine: Any, listener: TransactionListener) -> None:
        self._settings = settings
        self._db = db_engine
        self._listener = listener
        self._stop = asyncio.Event()

    async def stop(self) -> None:
        self._stop.set()

    async def _wait_for_topic(self) -> bool:
        """The listener creates the topic with the first dead letter, for ever.
        Subscribing earlier could make the broker create it with its default
        retention instead, and the messages would be lost in a week."""
        admin = AIOKafkaAdminClient(bootstrap_servers=self._settings.kafka_bootstrap_servers)
        await admin.start()
        try:
            while not self._stop.is_set():
                if self._settings.dlq_topic in await admin.list_topics():
                    return True
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self._settings.operations_poll_interval_s
                    )
            return False
        finally:
            await admin.close()

    async def _event(self, value: Any) -> Optional[str]:
        """What the message says, as JSON; ``None`` — it cannot be read."""
        try:
            event = await self._listener.decode(value)
        except PermanentMessageError:
            return None
        except Exception as exc:
            if is_outage(exc):
                raise  # the registry is down: copied later, but with its content
            log.warning("dead_letter_unreadable", error=f"{type(exc).__name__}: {exc}")
            return None
        return json.dumps(
            {name: _printable(event.get(name)) for name in _shown_fields(event)},
            ensure_ascii=False,
        )

    async def _row(self, record: Any) -> dict[str, Any]:
        headers = _headers(record)
        return {
            "topic": self._settings.dlq_topic,
            "partition": record.partition,
            "offset": record.offset,
            "message_at": _message_at(record),
            "source_topic": _printable(headers.get("dlq.source.topic", "")),
            "source": _printable(_source(headers)),
            "error": _printable(_error(headers)),
            "event": await self._event(record.value),
            "value": record.value,
        }

    async def copy(self, records: Sequence[Any]) -> None:
        rows = [await self._row(record) for record in records]
        async with self._db.begin() as conn:
            await conn.execute(_COPY_SQL, rows)
        log.info("dead_letters_copied", count=len(rows))

    async def run(self) -> None:
        if not await self._wait_for_topic():
            return
        consumer = AIOKafkaConsumer(
            self._settings.dlq_topic,
            bootstrap_servers=self._settings.kafka_bootstrap_servers,
            group_id=self._settings.consumer_group_dlq,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        try:
            await consumer.start()
            while not self._stop.is_set():
                batch = await consumer.getmany(timeout_ms=1000, max_records=self.BATCH)
                records = [record for messages in batch.values() for record in messages]
                if records:
                    await self.copy(records)
                    await consumer.commit()
        finally:
            with contextlib.suppress(Exception):
                await consumer.stop()


def _printable(value: Any) -> Optional[str]:
    return None if value is None else journal.printable(str(value))


async def run(args: argparse.Namespace, settings: Settings) -> int:
    db_engine, redis = build_clients(settings)
    try:
        engine = AccrualEngine(
            db_engine=db_engine,
            redis_client=redis,
            accruals_topic=settings.accruals_topic,
            accepted_offer_key_fmt=settings.accepted_offer_key_fmt,
        )
        listener = TransactionListener(settings, engine, redis)
        listener.connect_registry()
        letters = DeadLetters(settings, db_engine, listener)
        records = await letters.open(await read_topic(settings))
        if args.command == "list":
            return await letters.show(records)
        if args.command == "close":
            return await letters.close(records, args.ids, args.reason, args.by)
        return await letters.replay(records, None if args.all else args.ids, args.by)
    finally:
        await redis.aclose()
        await db_engine.dispose()


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.dlq",
        description="Покупки, отложенные сервисом начислений: показать, повторить, закрыть.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="отложенные сообщения и причины")
    replay = commands.add_parser("replay", help="обработать ещё раз")
    replay.add_argument("ids", nargs="*", metavar="ID")
    replay.add_argument("--all", action="store_true", help="все отложенные")
    close = commands.add_parser("close", help="закрыть без обработки")
    close.add_argument("ids", nargs="+", metavar="ID")
    close.add_argument("--reason", required=True, help="почему обрабатывать не нужно")
    for command in (replay, close):
        journal.add_by(command)
    args = parser.parse_args(argv)
    if args.command == "replay" and bool(args.ids) == args.all:
        replay.error("укажите ID или --all")
    if args.command == "close" and not args.reason.strip():
        close.error("причина не может быть пустой")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    # stdout is the command's answer; the engine's log goes to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    return asyncio.run(run(args, get_settings()))


if __name__ == "__main__":
    sys.exit(main())
