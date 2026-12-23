"""OutboxRelay — what is deleted, what stays, and what wakes the loop.

``FOR UPDATE SKIP LOCKED``, the commit and a real broker are covered by
tests/integration/test_outbox.py; here a scripted table and producer check the
decisions of the relay itself.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from app import outbox as mod
from app.config import Settings
from app.outbox import OutboxRelay


class Table:
    """``event_outbox``; a transaction applies its deletes on commit."""

    def __init__(self, *payloads: str) -> None:
        self.rows = [
            SimpleNamespace(event_id=i, topic="cashback.accrued", event_key="u", payload=p)
            for i, p in enumerate(payloads, 1)
        ]
        self.limits: list[int] = []

    def begin(self) -> Tx:
        return Tx(self)

    connect = begin


class Result(list):
    def all(self) -> list:
        return self

    def one(self) -> Any:
        return self[0]


class Tx:
    def __init__(self, table: Table) -> None:
        self.table, self.deleted = table, set()

    async def __aenter__(self) -> Tx:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.table.rows = [r for r in self.table.rows if r.event_id not in self.deleted]
        return False

    async def execute(self, stmt: Any, params: Optional[dict] = None) -> Result:
        if stmt is mod._TAKE_SQL:
            self.table.limits.append(params["limit"])
            return Result(self.table.rows[: params["limit"]])
        if stmt is mod._DELETE_SQL:
            self.deleted |= set(params["ids"])
            return Result()
        assert stmt is mod._BACKLOG_SQL
        return Result([SimpleNamespace(pending=len(self.table.rows), oldest_age=1.5)])


class Producer:
    """Acknowledges everything but ``refuse`` (error) and ``hang`` (never)."""

    def __init__(self, *, refuse: tuple = (), hang: tuple = ()) -> None:
        self.refuse, self.hang = refuse, hang
        self.sent: list[tuple] = []
        self.futures: list[asyncio.Future] = []

    async def send(self, topic: str, *, key: bytes, value: bytes) -> asyncio.Future:
        future = asyncio.get_running_loop().create_future()
        self.futures.append(future)
        if value.decode() in self.refuse:
            future.set_exception(ConnectionError("not acknowledged"))
        elif value.decode() not in self.hang:
            self.sent.append((topic, key, value))
            future.set_result(None)
        return future


def make(table: Table, producer: Optional[Producer] = None, **over: Any) -> OutboxRelay:
    return OutboxRelay(Settings(**over), table, producer=producer or Producer())


# ---------------------------------------------------------------------------
async def test_acknowledged_events_are_sent_in_order_and_deleted():
    table, producer = Table('{"n": 1}', '{"n": 2}'), Producer()

    assert await make(table, producer).publish_batch() == 2

    assert producer.sent == [
        ("cashback.accrued", b"u", b'{"n": 1}'),
        ("cashback.accrued", b"u", b'{"n": 2}'),
    ]
    assert table.rows == []


async def test_event_kafka_refused_stays_and_the_rest_is_not_sent_again():
    table = Table("a", "b", "c")
    before = mod.FAILURES._value.get()

    with pytest.raises(ConnectionError, match="not acknowledged"):
        await make(table, Producer(refuse=("b",))).publish_batch()

    assert [r.payload for r in table.rows] == ["b"]
    assert mod.FAILURES._value.get() == before + 1


async def test_silent_broker_does_not_hold_the_rows_for_ever():
    table, producer = Table("a", "b"), Producer(hang=("b",))

    with pytest.raises(TimeoutError):
        await make(table, producer, outbox_send_timeout_s=0.05).publish_batch()

    assert [r.payload for r in table.rows] == ["b"]
    assert not producer.futures[1].cancelled()  # aiokafka's own future


async def test_cancelled_pass_deletes_nothing():
    table = Table("a", "b")
    task = asyncio.create_task(make(table, Producer(hang=("b",))).publish_batch())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(table.rows) == 2  # "a" goes out again: at least once


async def _until(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_run_drains_the_backlog_then_waits_for_the_engine():
    table, producer = Table("a", "b", "c"), Producer()
    relay = make(table, producer, outbox_batch_size=2, outbox_poll_interval_s=3600)
    task = asyncio.create_task(relay.run())

    await _until(lambda: len(producer.sent) == 3)
    assert table.limits[:2] == [2, 2]  # by batches
    await _until(lambda: mod.PENDING._value.get() == 0)

    table.rows = Table("d").rows
    await asyncio.sleep(0.05)
    assert len(producer.sent) == 3  # an hour until the next poll …
    relay.notify()  # … but the engine woke it
    await _until(lambda: len(producer.sent) == 4)

    await relay.stop()
    await asyncio.wait_for(task, 2)
    assert relay._producer is producer  # injected: not the relay's to close


async def test_poll_finds_what_a_crashed_replica_left():
    table, producer = Table(), Producer()
    relay = make(table, producer, outbox_poll_interval_s=0.05)
    task = asyncio.create_task(relay.run())
    await asyncio.sleep(0.02)
    table.rows = Table("orphan").rows  # nobody calls notify()
    await _until(lambda: len(producer.sent) == 1)
    await relay.stop()
    await asyncio.wait_for(task, 2)


async def test_kafka_down_at_start_shows_the_backlog_and_fails_the_run(monkeypatch):
    stopped: list[bool] = []

    class Unreachable:
        def __init__(self, **kwargs: Any) -> None:
            assert kwargs["acks"] == "all"

        async def start(self) -> None:
            raise ConnectionError("kafka down")

        async def stop(self) -> None:
            stopped.append(True)

    monkeypatch.setattr(mod, "AIOKafkaProducer", Unreachable)
    table = Table("a", "b")
    relay = OutboxRelay(Settings(), table)

    with pytest.raises(ConnectionError):
        await relay.run()

    assert mod.PENDING._value.get() == 2 and mod.OLDEST_AGE._value.get() == 1.5
    assert stopped == [True] and relay._producer is None
    assert len(table.rows) == 2


async def test_own_producer_is_new_on_every_run(monkeypatch):
    log: list[str] = []

    class Kafka(Producer):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(refuse=("a",) if not log else ())

        async def start(self) -> None:
            log.append("start")

        async def stop(self) -> None:
            log.append("stop")

    monkeypatch.setattr(mod, "AIOKafkaProducer", Kafka)
    table = Table("a")
    relay = OutboxRelay(Settings(), table)

    with pytest.raises(ConnectionError):
        await relay.run()  # the supervisor restarts it
    assert log == ["start", "stop"] and len(table.rows) == 1

    task = asyncio.create_task(relay.run())
    await _until(lambda: not table.rows)
    await relay.stop()
    await asyncio.wait_for(task, 2)
    assert log == ["start", "stop", "start", "stop"]
