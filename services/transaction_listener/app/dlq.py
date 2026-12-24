"""Purchases and refunds the listener set aside in the DLQ: show, process again, close.

    python -m app.dlq list
    python -m app.dlq replay ID [ID ...]
    python -m app.dlq replay --all
    python -m app.dlq close ID [ID ...] --reason TEXT

ID is ``partition:offset`` in the DLQ topic, as ``list`` prints it.

``replay`` runs the message through the same code as the listener does, so the
rules, the locks and "one purchase is paid once" are the same. It helps once
the cause is gone: a schema registered again, a bug fixed. A message that is
bad in itself fails again and stays; ``close`` puts it away with a reason
(the source has to send a corrected purchase).

Nothing is deleted from the topic: what has been dealt with is remembered in
Postgres (``dead_letters_closed``, migration 014).

Exit code: 0 — everything asked for is done, 1 — something is not.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import UTC, datetime
from typing import Any, Optional, Sequence

import structlog
from aiokafka import AIOKafkaConsumer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient
from sqlalchemy import text

from app.accrual.engine import AccrualEngine
from app.config import Settings, get_settings
from app.listener import (
    REFUND_FIELDS,
    REQUIRED_FIELDS,
    PermanentMessageError,
    TransactionListener,
    is_outage,
)
from app.main import build_clients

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


def _id(record: Any) -> str:
    return f"{record.partition}:{record.offset}"


def _message_at(record: Any) -> datetime:
    return datetime.fromtimestamp(record.timestamp / 1000, UTC)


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

    async def _close(self, record: Any, outcome: str, reason: Optional[str] = None) -> None:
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

    @staticmethod
    def _source(record: Any) -> str:
        """The topic the message came from: it tells a purchase from a refund."""
        return dict(record.headers).get("dlq.source.topic", b"").decode("utf-8", "replace")

    # ------------------------------------------------------------------
    async def show(self, records: Sequence[Any]) -> int:
        readable = True
        for record in records:
            headers = {key: value.decode("utf-8", "replace") for key, value in record.headers}
            source = "{}[{}]@{}".format(
                *(
                    headers.get(f"dlq.source.{part}", "?")
                    for part in ("topic", "partition", "offset")
                )
            )
            print(f"{_id(record)}  {_message_at(record):%Y-%m-%d %H:%M:%S%z}  {source}")
            print(f"    {headers.get('dlq.error', 'причина не записана')}")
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
            fields = REFUND_FIELDS if "refund_id" in event else REQUIRED_FIELDS
            print("    " + "  ".join(f"{name}={event.get(name)}" for name in fields))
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

    async def replay(self, records: Sequence[Any], wanted: Optional[Sequence[str]]) -> int:
        """``wanted=None`` — every open message."""
        chosen, failed = (records, 0) if wanted is None else self._choose(records, wanted)
        done = 0
        for record in chosen:
            try:
                outcome = await self._listener.process(self._source(record), record.value)
                await self._close(record, outcome)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"{_id(record)}: не обработано — {type(exc).__name__}: {exc}")
                if is_outage(exc):
                    # About a dependency, not the message: the next would fail too.
                    print("Похоже на временный сбой, остальные не трогаю. Повторите позже.")
                    break
                continue
            done += 1
            print(f"{_id(record)}: обработано — {outcome}")
        print(f"Обработано: {done}, осталось отложенных: {len(records) - done}")
        return 1 if failed else 0

    async def close(self, records: Sequence[Any], wanted: Sequence[str], reason: str) -> int:
        chosen, unknown = self._choose(records, wanted)
        for record in chosen:
            await self._close(record, "dismissed", reason)
            print(f"{_id(record)}: закрыто")
        print(f"Закрыто: {len(chosen)}, осталось отложенных: {len(records) - len(chosen)}")
        return 1 if unknown else 0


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
            return await letters.close(records, args.ids, args.reason)
        return await letters.replay(records, None if args.all else args.ids)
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
