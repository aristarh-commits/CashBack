"""Продюсер Kafka подключается сам, даже если Kafka поднялась позже (B14)."""
from __future__ import annotations

import asyncio

import pytest
from app.connections import ProducerConnector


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
    await c.start(wait=0)                 # старт сервиса не ждёт Kafka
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
