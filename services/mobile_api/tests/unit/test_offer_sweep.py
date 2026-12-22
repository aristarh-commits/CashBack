"""Sweep истёкших офферов (B52): батчи до пустого хвоста, сбой не роняет
планировщик. Сам SQL — на настоящем Postgres в интеграционных тестах."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from app import scheduling


class _Result:
    def __init__(self, n: int) -> None:
        self._n = n

    def fetchall(self) -> list[Any]:
        return [SimpleNamespace(recommendation_id=i) for i in range(self._n)]


class _Engine:
    """Каждый ``begin()`` — новая транзакция; отдаёт заданные размеры батчей."""

    def __init__(self, batches: list[int], fail: bool = False) -> None:
        self.batches = list(batches)
        self.transactions = 0
        self.fail = fail

    def begin(self):
        engine = self

        class _Tx:
            async def __aenter__(self):
                engine.transactions += 1
                if engine.fail:
                    raise ConnectionError("db down")
                return self

            async def __aexit__(self, *exc: Any) -> bool:
                return False

            async def execute(self, clause: Any, params: dict) -> _Result:
                assert "SET response_status = 'EXPIRED'" in " ".join(str(clause).split())
                return _Result(engine.batches.pop(0))

        return _Tx()


async def test_sweep_repeats_full_batches_each_in_own_transaction():
    engine = _Engine([3, 3, 1])
    assert await scheduling.expire_offers(engine, batch=3) == 7
    assert engine.transactions == 3


async def test_sweep_stops_on_empty_batch():
    engine = _Engine([0])
    assert await scheduling.expire_offers(engine, batch=3) == 0
    assert engine.transactions == 1


async def test_sweep_failure_is_counted_not_raised():
    before = scheduling.SWEEP_FAILURES._value.get()
    await scheduling.run_expiry_sweep(_Engine([], fail=True))
    assert scheduling.SWEEP_FAILURES._value.get() == before + 1


@pytest.mark.parametrize("limit", [0, -2])
async def test_no_free_slots_means_no_resurface_query(limit):
    from app.api.mobile import _resurface_snoozed

    engine = _Engine([], fail=True)
    assert await _resurface_snoozed(engine, None, taken=set(), limit=limit) == []
    assert engine.transactions == 0
