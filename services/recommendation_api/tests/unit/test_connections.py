"""Мягкие зависимости подключаются сами, когда поднимаются (B14, B40)."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from app.connections import (
    ClickHouseUnavailable,
    LazyClickHouse,
    ProducerConnector,
    clickhouse_factory,
)


class _Producer:
    def __init__(self, fail: bool) -> None:
        self.fail, self.stopped = fail, 0

    async def start(self) -> None:
        if self.fail:
            raise ConnectionError("kafka is down")

    async def stop(self) -> None:
        self.stopped += 1


async def test_producer_is_ready_at_once_when_kafka_is_up():
    ready: list = []
    c = ProducerConnector(lambda: _Producer(False), ready.append)
    await c.start()
    assert len(ready) == 1
    await c.stop()
    assert ready[0].stopped == 1


async def test_producer_connects_after_kafka_comes_up():
    made: list[_Producer] = []
    ready: list[_Producer] = []

    def factory() -> _Producer:
        made.append(_Producer(fail=len(made) < 3))
        return made[-1]

    c = ProducerConnector(factory, ready.append, min_delay=0.01, max_delay=0.02)
    await c.start(wait=0)  # старт сервиса не ждёт Kafka
    assert ready == []
    for _ in range(200):
        if ready:
            break
        await asyncio.sleep(0.01)
    assert ready == [made[3]]
    # неудачные попытки закрыты — нет «Unclosed AIOKafkaProducer»
    assert [p.stopped for p in made] == [1, 1, 1, 0]
    await c.stop()
    assert made[3].stopped == 1


async def test_stop_while_connecting_closes_the_attempt():
    class _Hanging(_Producer):
        async def start(self) -> None:
            await asyncio.Event().wait()

    p = _Hanging(False)
    c = ProducerConnector(lambda: p, lambda _: pytest.fail("must not be ready"))
    await c.start(wait=0.01)
    await c.stop()
    assert p.stopped == 1


# ---------------------------------------------------------------------------
# ClickHouse
# ---------------------------------------------------------------------------
class _Client:
    def __init__(self) -> None:
        self.closed = False

    def query(self, sql, parameters=None):
        return (sql, parameters)

    def command(self, sql):
        return 1

    def close(self):
        self.closed = True


def test_clickhouse_connects_once_it_is_up(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    up, attempts, client = [False], [0], _Client()

    def factory():
        attempts[0] += 1
        if not up[0]:
            raise ConnectionError("clickhouse is down")
        return client

    ch = LazyClickHouse(factory, retry_seconds=5)
    with pytest.raises(ConnectionError):
        ch.command("SELECT 1")
    with pytest.raises(ClickHouseUnavailable):  # срок попытки не подошёл
        ch.command("SELECT 1")
    assert attempts == [1]
    up[0] = True
    now[0] += 5
    assert ch.command("SELECT 1") == 1
    assert ch.query("q", parameters={"a": 1}) == ("q", {"a": 1})
    assert attempts == [2]  # клиент один
    ch.close()
    assert client.closed


def test_only_one_thread_waits_for_a_hanging_connect():
    entered, release = threading.Event(), threading.Event()

    def factory():
        entered.set()
        release.wait(5)
        return _Client()

    ch = LazyClickHouse(factory)
    t = threading.Thread(target=ch.command, args=("SELECT 1",))
    t.start()
    assert entered.wait(5)
    with pytest.raises(ClickHouseUnavailable):  # сразу, а не через таймаут
        ch.command("SELECT 1")
    release.set()
    t.join(5)
    assert ch.command("SELECT 1") == 1


def test_clickhouse_client_has_no_session(monkeypatch):
    """Общий session_id параллельных запросов → SESSION_IS_LOCKED."""
    import clickhouse_connect
    from clickhouse_connect import common

    seen: dict = {}

    def get_client(**kw):
        seen.update(kw, session=common.get_setting("autogenerate_session_id"))
        return _Client()

    monkeypatch.setattr(clickhouse_connect, "get_client", get_client)
    clickhouse_factory(
        SimpleNamespace(
            clickhouse_host="h",
            clickhouse_http_port=1,
            clickhouse_user="u",
            clickhouse_password="p",
            clickhouse_db="d",
            clickhouse_secure=True,
            tls_ca_file="/ca.crt",
        )
    )()
    assert seen["session"] is False
    assert (seen["host"], seen["database"]) == ("h", "d")
    assert (seen["secure"], seen["ca_cert"]) == (True, "/ca.crt")
