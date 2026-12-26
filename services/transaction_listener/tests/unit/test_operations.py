"""The page "Операции": the loops without Kafka and Postgres.

What they do to the ledger is in tests/integration/test_operations.py, the
real topic — in tests/integration/test_listener_kafka.py.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app import dlq, journal, operations
from app.config import Settings
from app.listener import PermanentMessageError

APP = Path(operations.__file__).parent
TS = 1_766_400_000_123


def test_every_outcome_is_explained():
    """A new refusal of the engine or the listener must reach the page in words."""
    engine = (APP / "accrual" / "engine.py").read_text(encoding="utf-8")
    listener = (APP / "listener.py").read_text(encoding="utf-8")
    skipped = set(re.findall(r'_skip\(\s*"([a-z_]+)"', engine))
    returned = set(re.findall(r'(?:return |Decision\(\s*)"([a-z_]+)"', engine + listener))
    assert {"not_eligible", "budget_exhausted"} <= skipped and "no_offer" in returned
    # raised as an error / not an outcome of processing one message
    assert skipped | returned == set(journal.OUTCOMES) | {"refund_mismatch", "dead_lettered"}
    assert journal.explain("что-то новое") == "что-то новое"


def record(offset: int, value: bytes, **headers: bytes | None) -> Any:
    return SimpleNamespace(
        partition=0,
        offset=offset,
        timestamp=TS,
        value=value,
        headers=[(f"dlq.{k.replace('_', '.')}", v) for k, v in headers.items()],
    )


class Listener:
    def __init__(self, *results: Any) -> None:
        self.results = list(results)

    async def decode(self, value: Any) -> dict:
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class Db:
    """Collects what is inserted; ``fail`` — the insert raises."""

    def __init__(self, log: list[Any], fail: bool = False) -> None:
        self.log, self.fail = log, fail

    def begin(self) -> Db:
        return self

    async def __aenter__(self) -> Db:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    async def execute(self, _sql: Any, rows: list[dict]) -> None:
        if self.fail:
            raise ConnectionError("Postgres is down")
        self.log.append(("copied", rows))


@pytest.fixture()
def kafka(monkeypatch):
    """``AIOKafkaConsumer`` / admin client replaced; returns their log."""
    state = SimpleNamespace(log=[], topics=[[], ["transactions.accrual.dlq"]], batches=[])

    class Admin:
        def __init__(self, **_: Any) -> None: ...

        async def start(self) -> None:
            state.log.append("admin started")

        async def close(self) -> None:
            state.log.append("admin closed")

        async def list_topics(self) -> list[str]:
            return state.topics.pop(0) if len(state.topics) > 1 else state.topics[0]

    class Consumer:
        def __init__(self, *topics: str, **options: Any) -> None:
            state.options = {"topics": topics, **options}

        async def start(self) -> None:
            state.log.append("consumer started")

        async def stop(self) -> None:
            state.log.append("consumer stopped")

        async def getmany(self, **_: Any) -> dict:
            if not state.batches:
                await state.copier.stop()
                return {}
            return {"tp": state.batches.pop(0)}

        async def commit(self) -> None:
            state.log.append("committed")

    monkeypatch.setattr(dlq, "AIOKafkaAdminClient", Admin)
    monkeypatch.setattr(dlq, "AIOKafkaConsumer", Consumer)
    return state


def _copier(kafka: Any, listener: Any, *, fail: bool = False) -> dlq.DeadLetterCopier:
    settings = Settings(operations_poll_interval_s=0.01)
    kafka.copier = dlq.DeadLetterCopier(settings, Db(kafka.log, fail), listener)
    return kafka.copier


async def test_copies_what_can_be_read_and_then_commits(kafka):
    purchase = {
        "transaction_id": "tx\x00-1",
        "user_id": "u",
        "mcc_code": "5411",
        "amount": "10.00",
        "transaction_date": datetime(2026, 12, 20, tzinfo=UTC),
        "metadata": None,
    }
    refund = {"refund_id": "rf-1", "transaction_id": "tx-1", "amount": "5.00"}
    kafka.batches = [
        [
            record(0, b"a", source_topic=b"transactions.raw", error=b"bug \x00"),
            record(1, b"b", source_topic=b"transactions.refunds", source_partition=None),
            record(2, b"c"),
            record(3, b"d"),
        ]
    ]
    listener = Listener(purchase, refund, PermanentMessageError("junk"), KeyError("odd"))

    await asyncio.wait_for(_copier(kafka, listener).run(), timeout=5)

    (_, rows) = next(entry for entry in kafka.log if entry[0] == "copied")
    assert [entry if isinstance(entry, str) else entry[0] for entry in kafka.log] == [
        "admin started",
        "admin closed",
        "consumer started",
        "copied",
        "committed",
        "consumer stopped",
    ]
    assert kafka.options["topics"] == ("transactions.accrual.dlq",)
    assert kafka.options["enable_auto_commit"] is False
    assert kafka.options["auto_offset_reset"] == "earliest"
    events = [row["event"] and json.loads(row["event"]) for row in rows]
    assert events[0] == {
        "transaction_id": "tx\ufffd-1",
        "user_id": "u",
        "mcc_code": "5411",
        "amount": "10.00",
        "transaction_date": "2026-12-20 00:00:00+00:00",
    }
    assert events[1]["refund_id"] == "rf-1" and events[1]["user_id"] is None
    assert events[2:] == [None, None]
    assert rows[0]["error"] == "bug \ufffd" and rows[2]["error"] == "причина не записана"
    assert rows[1]["source"] == "transactions.refunds[]@?"
    assert [row["value"] for row in rows] == [b"a", b"b", b"c", b"d"]


@pytest.mark.parametrize("failing", ["registry", "postgres"])
async def test_nothing_is_committed_past_an_outage(kafka, failing):
    kafka.batches = [[record(0, b"a")]]
    down = failing == "registry"
    listener = Listener(ConnectionError("registry") if down else {"transaction_id": "tx"})
    with pytest.raises(ConnectionError):
        await _copier(kafka, listener, fail=not down).run()
    assert "committed" not in kafka.log and kafka.log[-1] == "consumer stopped"


async def test_stops_while_there_is_no_topic(kafka):
    kafka.topics = [["transactions.raw"]]
    copier = _copier(kafka, Listener())
    loop = asyncio.create_task(copier.run())
    await asyncio.sleep(0.05)
    assert not loop.done()
    await copier.stop()
    await asyncio.wait_for(loop, timeout=5)
    assert kafka.log == ["admin started", "admin closed"]  # and no consumer


def test_a_copied_letter_is_the_record_it_was_copied_from():
    original = record(7, b"value", source_topic=b"transactions.refunds")
    letter = SimpleNamespace(
        partition_id=0,
        message_offset=7,
        message_at=dlq._message_at(original),
        source_topic="transactions.refunds",
        value=b"value",
    )
    copy = operations._record(letter)
    assert vars(copy) == vars(original)


async def test_the_worker_drains_the_queue_and_then_waits():
    worker = operations.OperationsWorker(
        Settings(operations_poll_interval_s=0.01),
        None,
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    answers = [True, True, False, True, False]
    seen = []

    async def execute_next() -> bool:
        if not answers:
            await worker.stop()
            return False
        seen.append(answers.pop(0))
        return seen[-1]

    worker.execute_next = execute_next  # type: ignore[method-assign]
    await asyncio.wait_for(worker.run(), timeout=5)
    assert seen == [True, True, False, True, False]
