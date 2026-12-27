"""Requests of the page "Операции" on Postgres at alembic head + real Redis.

campaign_manager writes the requests, ``DeadLetterCopier`` the dead letters
(its test, with Kafka, is in test_listener_kafka.py); here both are inserted.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.accrual.engine import AccrualEngine
from app.config import Settings
from app.listener import PermanentMessageError
from app.operations import OperationsWorker
from sqlalchemy import text

from tests.integration.seed import Seed
from tests.integration.test_unpaid import _finding

pytestmark = pytest.mark.integration

AT = datetime(2026, 12, 20, 10, 0, 0, 123000, tzinfo=UTC)
LETTER = f"0:7@{int(AT.timestamp() * 1000)}"


class Processor:
    """Stands in for the listener: value → outcome or the exception raised."""

    def __init__(self, **results: Any) -> None:
        self.results = results
        self.calls: list[tuple[str, bytes]] = []

    async def process(self, topic: str, value: bytes) -> str:
        self.calls.append((topic, value))
        result = self.results[value.decode()]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture()
async def seed(db, redis):
    async with db.begin() as conn:  # the session database is shared
        await conn.execute(
            text("TRUNCATE operation_requests, dead_letters, dead_letters_closed, unpaid_purchases")
        )
    return Seed(db, redis)


@pytest.fixture()
def worker(db, redis, pg_dsn, redis_url):
    settings = Settings(postgres_dsn=pg_dsn, redis_url=redis_url, operations_poll_interval_s=0.05)
    engine = AccrualEngine(db, redis, accruals_topic=settings.accruals_topic)

    def _worker(processor: Any = None, engine: Any = engine) -> OperationsWorker:
        return OperationsWorker(settings, db, engine, processor or Processor())

    return _worker


async def _request(db, object_: str, target: str, action: str = "retry") -> str:
    async with db.begin() as conn:
        return (
            await conn.execute(
                text(
                    "INSERT INTO operation_requests (object, action, target, reason, "
                    "requested_by_email, requested_at) VALUES (:object, :action, :target, "
                    ":reason, 'admin@example.com', clock_timestamp()) RETURNING request_id"
                ),
                {
                    "object": object_,
                    "action": action,
                    "target": target,
                    "reason": "так надо" if action == "close" else None,
                },
            )
        ).scalar_one()


async def _outcome(db, request_id: Any) -> tuple[str, str | None]:
    async with db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT status, result, finished_at FROM operation_requests "
                    "WHERE request_id = :id"
                ),
                {"id": request_id},
            )
        ).one()
    assert (row.finished_at is None) == (row.status == "PENDING")
    return row.status, row.result


async def _letter(db, value: bytes | None) -> str:
    async with db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at, "
                "source_topic, source, error, event, value) VALUES ('transactions.accrual.dlq', "
                "0, 7, :at, 'transactions.raw', 'transactions.raw[0]@7', 'bug', "
                "CAST(:event AS jsonb), :value)"
            ),
            {"at": AT, "event": json.dumps({"transaction_id": "tx"}), "value": value},
        )
        return (await conn.execute(text("SELECT letter_id FROM dead_letters_open"))).scalar_one()


async def test_pays_a_finding_once(seed, worker):
    cid = await seed.campaign()
    tx = await _finding(seed, await seed.accepted_offer(cid))
    first = await _request(seed.db, "unpaid", tx)
    w = worker()

    assert await w.execute_next() is True
    assert await _outcome(seed.db, first) == ("DONE", "начислено 50.00 ₽")
    # Asked again — as after a crash between the accrual and the answer.
    again = await _request(seed.db, "unpaid", tx)
    assert await w.execute_next() is True
    assert await _outcome(seed.db, again) == ("DONE", "уже начислено 50.00 ₽")
    assert await w.execute_next() is False

    [row] = await seed.accruals(campaign_id=cid)
    assert row.transaction_id == tx
    assert await seed.budget_spent(cid) == Decimal("50.00")
    assert len(await seed.events(cid)) == 1


async def test_a_refusal_is_explained_and_the_finding_stays(seed, worker):
    cid = await seed.campaign(status="PAUSED")
    paused = await _finding(seed, await seed.accepted_offer(cid))
    dismissed = await _finding(seed, await seed.accepted_offer(await seed.campaign()))
    async with seed.db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'возврат' "
                "WHERE transaction_id = :tx"
            ),
            {"tx": dismissed},
        )
    requests = [await _request(seed.db, "unpaid", tx) for tx in (paused, dismissed)]

    w = worker()
    assert [await w.execute_next() for _ in range(3)] == [True, True, False]

    status, result = await _outcome(seed.db, requests[0])
    assert status == "FAILED" and "условия кампании сейчас не выполнены" in result
    status, result = await _outcome(seed.db, requests[1])
    assert status == "FAILED" and "больше не открыта" in result
    async with seed.db.connect() as conn:
        still_open = (
            await conn.execute(text("SELECT transaction_id FROM unpaid_purchases_open"))
        ).scalars()
        assert list(still_open) == [paused]


async def test_requests_of_others_are_left_to_them(seed, worker):
    mine_not = [
        await _request(seed.db, "quarantine", "dt=2026-12-20/rejected_1.jsonl"),
        await _request(seed.db, "unpaid", "tx-1", action="close"),
        await _request(seed.db, "dead_letter", LETTER, action="close"),
    ]
    assert await worker().execute_next() is False
    assert {await _outcome(seed.db, r) for r in mine_not} == {("PENDING", None)}


async def test_replays_a_message_with_its_own_topic_and_closes_it(seed, worker):
    assert await _letter(seed.db, b"good") == LETTER
    request = await _request(seed.db, "dead_letter", LETTER)
    processor = Processor(good="no_offer")
    w = worker(processor)

    assert await w.execute_next()
    status, result = await _outcome(seed.db, request)
    assert status == "DONE" and "нет предложения" in result
    assert processor.calls == [("transactions.raw", b"good")]
    async with seed.db.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM dead_letters_open"))).scalar() == 0
        [closed] = (
            await conn.execute(text("SELECT message_at, outcome FROM dead_letters_closed"))
        ).all()
    assert tuple(closed) == (AT, "no_offer")

    again = await _request(seed.db, "dead_letter", LETTER)
    assert await w.execute_next()
    status, result = await _outcome(seed.db, again)
    assert status == "DONE" and result.startswith("уже обработано")
    assert len(processor.calls) == 1


async def test_a_message_that_fails_again_stays_and_a_closed_one_is_not_processed(seed, worker):
    await _letter(seed.db, b"junk")
    processor = Processor(junk=PermanentMessageError("не покупка \x00"))
    w = worker(processor)
    request = await _request(seed.db, "dead_letter", LETTER)
    assert await w.execute_next()
    status, result = await _outcome(seed.db, request)
    assert status == "FAILED" and "не обработано снова" in result and "не покупка" in result

    async with seed.db.begin() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM dead_letters_open"))).scalar() == 1
        await conn.execute(
            text(
                "INSERT INTO dead_letters_closed (topic, partition_id, message_offset, "
                "message_at, outcome, reason) VALUES ('transactions.accrual.dlq', 0, 7, :at, "
                "'dismissed', 'мусор')"
            ),
            {"at": AT},
        )
    for target in (LETTER, "0:8@1"):
        request = await _request(seed.db, "dead_letter", target)
        assert await w.execute_next()
        status, result = await _outcome(seed.db, request)
        assert status == "FAILED" and "нет среди отложенных" in result
    assert len(processor.calls) == 1


async def test_an_outage_leaves_the_request_and_a_bug_is_its_answer(seed, worker):
    tx = await _finding(seed, await seed.accepted_offer(await seed.campaign()))
    request = await _request(seed.db, "unpaid", tx)

    class Broken:
        def __init__(self, error: Exception) -> None:
            self.error = error

        async def accrue(self, **_: Any) -> Any:
            raise self.error

    with pytest.raises(ConnectionError):
        await worker(engine=Broken(ConnectionError("Redis is down"))).execute_next()
    assert await _outcome(seed.db, request) == ("PENDING", None)

    await _letter(seed.db, b"good")
    letter = await _request(seed.db, "dead_letter", LETTER)
    assert await worker(engine=Broken(KeyError("x"))).execute_next()
    status, result = await _outcome(seed.db, request)
    assert status == "FAILED" and "ошибка: KeyError" in result
    with pytest.raises(ConnectionError):
        await worker(Processor(good=ConnectionError("registry"))).execute_next()
    assert await _outcome(seed.db, letter) == ("PENDING", None)


async def test_replicas_share_the_queue_and_the_loop_stops(seed, worker):
    cid = await seed.campaign()
    found = [await _finding(seed, await seed.accepted_offer(cid)) for _ in range(6)]
    requests = [await _request(seed.db, "unpaid", tx) for tx in found]
    workers = [worker(), worker()]
    loops = [asyncio.create_task(w.run()) for w in workers]
    try:
        async with asyncio.timeout(20):
            while {(await _outcome(seed.db, r))[0] for r in requests} != {"DONE"}:
                await asyncio.sleep(0.05)
    finally:
        for w in workers:
            await w.stop()
        await asyncio.wait_for(asyncio.gather(*loops), timeout=5)
    assert {await _outcome(seed.db, r) for r in requests} == {("DONE", "начислено 50.00 ₽")}
    assert len({row.transaction_id for row in await seed.accruals(campaign_id=cid)}) == 6
    assert uuid.UUID(str(requests[0]))
