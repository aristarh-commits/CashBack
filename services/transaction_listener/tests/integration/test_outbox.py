"""OutboxRelay on real Postgres and Kafka: an accrual's event is not lost.

The session database is shared, so a relay may also deliver events other tests
left behind (to their own topics); every test reads only its topic.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from aiokafka.errors import KafkaConnectionError
from app.accrual.engine import AccrualEngine
from app.config import Settings
from app.main import supervise
from app.outbox import OutboxRelay

from tests.integration.kafka_io import create_topic, read_all
from tests.integration.seed import Seed

pytestmark = pytest.mark.integration


@pytest.fixture()
async def topic(kafka_stack) -> str:
    name = f"cashback.accrued.it-{uuid.uuid4().hex[:10]}"
    await create_topic(kafka_stack[0], name)
    return name


def _settings(kafka_stack, **over) -> Settings:
    return Settings(kafka_bootstrap_servers=kafka_stack[0], outbox_poll_interval_s=0.2, **over)


async def _accrue(db, redis, topic: str, n: int) -> tuple[Seed, str, set[str]]:
    """``n`` accruals of one campaign, no relay around → (seed, campaign, ids)."""
    seed, engine = Seed(db, redis), AccrualEngine(db, redis, accruals_topic=topic)
    cid = await seed.campaign()
    ids = set()
    for _ in range(n):
        offer = await seed.accepted_offer(cid)
        result = await engine.accrue(
            user_id=offer.user_id,
            campaign_id=cid,
            recommendation_id=offer.recommendation_id,
            transaction_id=f"tx-{uuid.uuid4().hex}",
            mcc="5411",
            amount=Decimal("1500.00"),
            transaction_at=datetime.now(UTC),
        )
        ids.add(str(result.accrual_id))
    return seed, cid, ids


async def _drained(seed: Seed, cid: str) -> bool:
    for _ in range(150):
        if not await seed.events(cid):
            return True
        await asyncio.sleep(0.2)
    return False


async def test_event_survives_a_kafka_outage_and_a_restart(db, redis, kafka_stack, topic):
    seed, cid, ids = await _accrue(db, redis, topic, 1)

    # Kafka is unreachable while the accrual's process is alive …
    down = OutboxRelay(Settings(kafka_bootstrap_servers="127.0.0.1:1"), db)
    with pytest.raises(KafkaConnectionError):
        await down.run()
    assert len(await seed.events(cid)) == 1

    # … and a new one delivers the event once it is back.
    stop = asyncio.Event()
    relay = OutboxRelay(_settings(kafka_stack), db)
    task = asyncio.create_task(supervise("outbox", relay.run, stop))
    try:
        assert await _drained(seed, cid)
    finally:
        stop.set()
        await relay.stop()
        await asyncio.wait_for(task, 15)
    [record] = await read_all(kafka_stack[0], topic, expect=1)
    body = json.loads(record.value)
    assert {body["accrual_id"]} == ids
    assert record.key.decode() == body["user_id"]
    assert body["cashback_amount"] == "75.00"  # money stays a string


async def test_two_replicas_deliver_every_event_once(db, redis, kafka_stack, topic):
    seed, cid, ids = await _accrue(db, redis, topic, 30)
    relays = [OutboxRelay(_settings(kafka_stack, outbox_batch_size=4), db) for _ in range(2)]
    tasks = [asyncio.create_task(relay.run()) for relay in relays]
    try:
        assert await _drained(seed, cid)
    finally:
        for relay in relays:
            await relay.stop()
        await asyncio.wait_for(asyncio.gather(*tasks), 15)

    records = await read_all(kafka_stack[0], topic, expect=31, timeout=3)  # 31st never comes
    assert len(records) == 30
    assert {json.loads(r.value)["accrual_id"] for r in records} == ids


async def test_rolled_back_pass_leaves_the_event_for_the_next_one(db, redis, kafka_stack, topic):
    """The process died between Kafka's acknowledgement and the commit: the
    event goes out again — at least once, never zero times."""
    seed, cid, ids = await _accrue(db, redis, topic, 1)

    class DiesBeforeCommit:
        def begin(self):
            real = db.begin()

            class Tx:
                async def __aenter__(self):
                    return await real.__aenter__()

                async def __aexit__(self, *exc):
                    await real.__aexit__(RuntimeError, RuntimeError("killed"), None)
                    raise RuntimeError("killed")

            return Tx()

    from aiokafka import AIOKafkaProducer

    producer = AIOKafkaProducer(bootstrap_servers=kafka_stack[0], acks="all")
    await producer.start()
    try:
        with pytest.raises(RuntimeError, match="killed"):
            await OutboxRelay(
                _settings(kafka_stack), DiesBeforeCommit(), producer=producer
            ).publish_batch()
        assert len(await seed.events(cid)) == 1
        while await seed.events(cid):
            assert await OutboxRelay(_settings(kafka_stack), db, producer=producer).publish_batch()
    finally:
        await producer.stop()

    records = await read_all(kafka_stack[0], topic, expect=2)
    assert [json.loads(r.value)["accrual_id"] for r in records] == [*ids, *ids]
