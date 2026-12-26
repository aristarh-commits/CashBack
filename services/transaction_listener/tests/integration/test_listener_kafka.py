"""TransactionListener on real Kafka + Schema Registry + Postgres + Redis (B45).

The whole money path of the service: Avro TransactionEvent → the listener
(the production class and AccrualEngine) → the ledger in Postgres at alembic
head. Proves, live:

* ``auto_offset_reset='earliest'``: a purchase published before the group
  ever committed is accrued (with 'latest' it was silently skipped);
* single use: a second purchase on the same offer, and the whole topic
  re-read by a new consumer group, pay nothing more;
* permanent failures (not Avro, unparsable ``transaction_date``) go to the
  DLQ topic with the raw bytes and the error, the partition moves on;
  ``app.dlq`` pays them once the cause is gone, exactly once;
* a purchase the code always fails on is dead-lettered after a few attempts;
  meanwhile the other partition is not held up, and nothing behind it is lost;
* a Postgres outage in the middle of a batch loses nothing: the done prefix
  is committed, the failed offset is re-read with backoff and every
  purchase is paid exactly once after recovery;
* 20 purchases consumed concurrently by 4 listeners never exceed the
  campaign's daily limit;
* purchases processed after their offer ended — its key expired, the campaign
  already completed, or the key taken over by the next offer — are paid.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from aiokafka.admin import AIOKafkaAdminClient
from app import dlq
from app import listener as listener_module
from app.accrual.engine import AccrualEngine
from app.config import Settings
from app.listener import RETRIES, PermanentMessageError, TransactionListener
from app.main import supervise
from app.operations import OperationsWorker
from app.outbox import OutboxRelay
from sqlalchemy import text

from tests.integration.kafka_io import (
    committed,
    create_topic,
    publish_avro,
    publish_raw,
    read_all,
    refund_event,
    transaction_event,
)
from tests.integration.seed import Seed

pytestmark = pytest.mark.integration

WAIT_S = 60.0


async def _eventually(probe, *, timeout: float = WAIT_S, interval: float = 0.2) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = await probe()
        if value or loop.time() >= deadline:
            return value
        await asyncio.sleep(interval)


class Stack:
    """Settings of one test (own topics / group) + running listeners."""

    def __init__(self, kafka_stack, pg_dsn: str, redis_url: str, seed: Seed) -> None:
        self.bootstrap, self.registry = kafka_stack
        suffix = uuid.uuid4().hex[:10]
        self.settings = Settings(
            kafka_bootstrap_servers=self.bootstrap,
            schema_registry_url=self.registry,
            transactions_topic=f"transactions.raw.it-{suffix}",
            refunds_topic=f"transactions.refunds.it-{suffix}",
            accruals_topic=f"cashback.accrued.it-{suffix}",
            consumer_group_accrual=f"cashback-accrual-it-{suffix}",
            dlq_topic=f"transactions.accrual.dlq.it-{suffix}",
            consumer_group_dlq=f"cashback-accrual-dlq-it-{suffix}",
            operations_poll_interval_s=0.2,
            postgres_dsn=pg_dsn,
            redis_url=redis_url,
            retry_backoff_initial_s=0.2,
            retry_backoff_max_s=1.0,
        )
        self.seed = seed
        self.listeners: list[TransactionListener] = []
        self._tasks: list[asyncio.Task] = []
        self._closers: list[Any] = []

    async def start_listener(self, *, group: str | None = None, wrap=None) -> TransactionListener:
        from redis.asyncio import Redis
        from sqlalchemy.ext.asyncio import create_async_engine

        settings = self.settings
        if group is not None:
            settings = settings.model_copy(update={"consumer_group_accrual": group})
        # As app.main builds them.
        db = create_async_engine(
            settings.postgres_dsn,
            pool_pre_ping=True,
            connect_args={"command_timeout": settings.postgres_command_timeout_s},
        )
        redis = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=settings.redis_socket_timeout_s,
        )
        relay = OutboxRelay(settings, db)
        engine = AccrualEngine(
            db,
            redis,
            accruals_topic=settings.accruals_topic,
            accepted_offer_key_fmt=settings.accepted_offer_key_fmt,
            on_event=relay.notify,
        )
        listener = TransactionListener(settings, wrap(engine) if wrap else engine, redis)
        self.listeners.append(listener)
        self._tasks += [
            asyncio.create_task(listener.run()),
            asyncio.create_task(
                supervise("outbox", relay.run, asyncio.Event(), initial_delay=0.2, max_delay=1.0)
            ),
        ]
        self._closers += [redis.aclose, db.dispose]
        return listener

    async def publish(self, *events: dict, partition: int | None = None) -> None:
        await publish_avro(
            self.bootstrap,
            self.registry,
            self.settings.transactions_topic,
            events,
            partition=partition,
        )

    async def committed(self, group: str | None = None, partitions: int = 1) -> int:
        offsets = await committed(
            self.bootstrap,
            group or self.settings.consumer_group_accrual,
            self.settings.transactions_topic,
            partitions,
        )
        return sum(o or 0 for o in offsets.values())

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for close in self._closers:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture()
async def stack(kafka_stack, pg_dsn, redis_url, db, redis):
    s = Stack(kafka_stack, pg_dsn, redis_url, Seed(db, redis))
    await create_topic(s.bootstrap, s.settings.transactions_topic)
    try:
        yield s
    finally:
        await s.close()


async def _wait_accruals(seed: Seed, campaign_id: str, n: int, timeout: float = WAIT_S):
    async def probe():
        rows = await seed.accruals(campaign_id=campaign_id)
        return rows if len(rows) >= n else None

    return await _eventually(probe, timeout=timeout) or await seed.accruals(campaign_id=campaign_id)


async def _key_gone(seed: Seed, key: str) -> bool:
    """The key is deleted right after the commit, not atomically with it."""

    async def probe():
        return await seed.redis.get(key) is None

    return await _eventually(probe, timeout=10.0)


async def _wait_committed(
    stack: Stack, n: int, *, group: str | None = None, partitions: int = 1
) -> int:
    async def probe():
        return await stack.committed(group, partitions) >= n

    await _eventually(probe)
    return await stack.committed(group, partitions)


# ---------------------------------------------------------------------------
async def test_purchase_published_before_the_group_existed_is_accrued(stack):
    """earliest: the event is on the topic before the listener ever ran."""
    seed = stack.seed
    cid = await seed.campaign(rate="5.00")
    offer = await seed.accepted_offer(cid)
    event = transaction_event(user_id=offer.user_id, amount="1500.00")
    await stack.publish(event)

    await stack.start_listener()

    [row] = await _wait_accruals(seed, cid, 1)
    assert row.transaction_id == event["transaction_id"]
    assert row.recommendation_id == offer.recommendation_id
    assert row.cashback_amount == Decimal("75.00")
    assert await seed.budget_spent(cid) == Decimal("75.00")
    assert await _key_gone(seed, offer.key)
    [published] = await read_all(stack.bootstrap, stack.settings.accruals_topic, expect=1)
    body = json.loads(published.value)
    assert body["recommendation_id"] == offer.recommendation_id
    assert body["transaction_at"] == event["transaction_date"]
    assert await _wait_committed(stack, 1) == 1


async def test_same_offer_is_paid_once_even_when_the_topic_is_replayed(stack):
    seed = stack.seed
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    first = transaction_event(user_id=offer.user_id)
    await stack.start_listener()
    await stack.publish(first)
    assert len(await _wait_accruals(seed, cid, 1)) == 1

    # The DEL after the commit "was lost": the key says "accepted" again.
    await seed.activate(offer.user_id, offer.mcc, cid, offer.recommendation_id)
    second = transaction_event(user_id=offer.user_id, amount="5000.00")
    await stack.publish(second)
    assert await _wait_committed(stack, 2) == 2
    # … and every message is redelivered to a brand-new group.
    replay_group = f"{stack.settings.consumer_group_accrual}-replay"
    await stack.start_listener(group=replay_group)
    assert await _wait_committed(stack, 2, group=replay_group) == 2

    rows = await seed.accruals(campaign_id=cid)
    assert [r.transaction_id for r in rows] == [first["transaction_id"]]
    assert await seed.budget_spent(cid) == Decimal("75.00")
    assert await _key_gone(seed, offer.key)


async def test_permanent_failures_go_to_the_dlq_and_the_partition_moves_on(stack):
    seed = stack.seed
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    as_json = json.dumps(transaction_event(user_id=offer.user_id)).encode("utf-8")
    bad_date = transaction_event(user_id=offer.user_id, transaction_date="yesterday")
    good = transaction_event(user_id=offer.user_id)
    await publish_raw(stack.bootstrap, stack.settings.transactions_topic, as_json, key=b"k-json")
    await stack.publish(bad_date)
    await stack.publish(good)

    await stack.start_listener()

    [row] = await _wait_accruals(seed, cid, 1)
    assert row.transaction_id == good["transaction_id"]
    assert await _wait_committed(stack, 3) == 3
    dead = await read_all(stack.bootstrap, stack.settings.dlq_topic, expect=2)
    assert len(dead) == 2
    assert dead[0].value == as_json and dead[0].key == b"k-json"
    headers = [dict(d.headers) for d in dead]
    assert b"wire format" in headers[0]["dlq.error"]
    assert b"transaction_date" in headers[1]["dlq.error"]
    assert [h["dlq.source.offset"] for h in headers] == [b"0", b"1"]
    assert {h["dlq.source.topic"] for h in headers} == {stack.settings.transactions_topic.encode()}


async def _dlq(stack: Stack, *argv: str) -> int:
    by = () if argv[0] == "list" else ("--by", "ivanov")
    return await dlq.run(dlq.parse_args([*argv, *by]), stack.settings)


async def _journal(db: Any, topic_event: str) -> list[tuple]:
    """What the page shows about one message, oldest first."""
    async with db.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT action, status, result, reason, requested_by_email "
                "FROM operation_requests WHERE object = 'dead_letter' AND target = :target "
                "ORDER BY requested_at"
            ),
            {"target": topic_event},
        )
        return [tuple(row) for row in rows]


async def test_dead_letters_are_paid_once_after_the_cause_is_gone(stack, db, monkeypatch, capsys):
    """app.dlq: the topic, the registry and the ledger are real. The cause is a
    bug in the listener: it refuses a purchase that is fine."""
    seed = stack.seed
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    assert await _dlq(stack, "list") == 0  # no DLQ topic yet
    assert capsys.readouterr().out == "Отложенных сообщений: 0\n"

    def buggy(evt):
        raise PermanentMessageError("ошибка в коде")

    with monkeypatch.context() as patch:
        patch.setattr(listener_module, "parse_transaction", buggy)
        good = transaction_event(user_id=offer.user_id)
        await stack.publish(good)
        await publish_raw(stack.bootstrap, stack.settings.transactions_topic, b"junk")
        await stack.start_listener()
        assert await _wait_committed(stack, 2) == 2
        assert await _dlq(stack, "replay", "0:0") == 1  # the bug is still there
    assert await seed.accruals(campaign_id=cid) == []

    capsys.readouterr()
    assert await _dlq(stack, "list") == 0
    out = capsys.readouterr().out
    assert "ошибка в коде" in out and f"transaction_id={good['transaction_id']}" in out
    assert "Отложенных сообщений: 2" in out

    assert await _dlq(stack, "replay", "--all") == 1  # junk stays
    out = capsys.readouterr().out
    assert "0:0: обработано — accrued" in out and "0:1: не обработано — " in out
    [row] = await seed.accruals(campaign_id=cid)
    assert row.transaction_id == good["transaction_id"]

    purchase, junk = map(dlq.letter_id, await dlq.read_topic(stack.settings))
    who = "ivanov (командой)"
    assert await _journal(db, purchase) == [
        (
            "retry",
            "FAILED",
            "не обработано снова: PermanentMessageError: ошибка в коде",
            None,
            who,
        ),
        ("retry", "DONE", "обработано: кэшбэк начислен", None, who),
    ]
    assert await _dlq(stack, "replay", "0:0") == 1  # dealt with already
    assert await _dlq(stack, "close", "0:1", "--reason", "не покупка") == 0
    assert (await _journal(db, junk))[-1] == ("close", "DONE", "закрыто", "не покупка", who)
    capsys.readouterr()
    assert await _dlq(stack, "list") == 0
    assert capsys.readouterr().out == "Отложенных сообщений: 0\n"
    assert len(await seed.accruals(campaign_id=cid)) == 1


async def test_purchase_dated_in_the_future_is_paid_once_its_time_comes(stack, capsys):
    """Two hours ahead: set aside, refused while the time is not there, then
    paid by ``app.dlq`` under the usual rules. The clock is moved by the
    tolerance: a test cannot wait for two hours."""
    seed = stack.seed
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    ahead = (datetime.now(UTC) + timedelta(hours=2)).isoformat(timespec="seconds")
    early = transaction_event(user_id=offer.user_id, transaction_date=ahead)
    await stack.publish(early)
    await stack.start_listener()

    assert await _wait_committed(stack, 1) == 1
    assert await seed.accruals(campaign_id=cid) == []
    assert await _dlq(stack, "replay", "0:0") == 1
    assert "transaction_date is in the future" in capsys.readouterr().out

    stack.settings.future_purchase_tolerance_s = 3 * 3600
    assert await _dlq(stack, "replay", "0:0") == 0
    [row] = await seed.accruals(campaign_id=cid)
    assert row.transaction_id == early["transaction_id"]


async def test_the_admin_panel_sees_the_dead_letters_and_replays_them(
    stack, db, redis, monkeypatch
):
    """The copy in Postgres is enough: what the page shows and what it replays."""
    seed, topic = stack.seed, stack.settings.dlq_topic
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    engine = AccrualEngine(db, redis, accruals_topic=stack.settings.accruals_topic)
    processor = TransactionListener(stack.settings, engine, redis)
    processor.connect_registry()
    copiers = [dlq.DeadLetterCopier(stack.settings, db, processor)]
    loops = [asyncio.create_task(copiers[0].run())]
    good = transaction_event(user_id=offer.user_id)

    async def letters() -> list[Any]:
        async with db.connect() as conn:
            return (
                await conn.execute(
                    text(
                        "SELECT letter_id, source_topic, source, error, event, value "
                        "FROM dead_letters_open WHERE topic = :topic ORDER BY message_offset"
                    ),
                    {"topic": topic},
                )
            ).all()

    async def two_letters() -> list[Any]:
        rows = await letters()
        return rows if len(rows) == 2 else []

    try:
        await asyncio.sleep(1.0)  # several polls: the topic must not appear from them
        admin = AIOKafkaAdminClient(bootstrap_servers=stack.bootstrap)
        await admin.start()
        try:
            assert topic not in await admin.list_topics()
        finally:
            await admin.close()

        def buggy(evt):
            raise PermanentMessageError("ошибка в коде")

        with monkeypatch.context() as patch:
            patch.setattr(listener_module, "parse_transaction", buggy)
            await stack.publish(good)
            await publish_raw(stack.bootstrap, stack.settings.transactions_topic, b"junk")
            await stack.start_listener()
            purchase, junk = await _eventually(two_letters)

        assert purchase.event == {name: good[name] for name in listener_module.REQUIRED_FIELDS}
        assert (junk.event, junk.value) == (None, b"junk")
        assert purchase.source_topic == stack.settings.transactions_topic
        assert purchase.source == f"{purchase.source_topic}[0]@0"
        assert "ошибка в коде" in purchase.error and "wire format" in junk.error

        # A lost group reads the topic again: nothing is copied twice.
        lost = stack.settings.model_copy(update={"consumer_group_dlq": f"{topic}-new"})
        copiers.append(dlq.DeadLetterCopier(lost, db, processor))
        loops.append(asyncio.create_task(copiers[1].run()))

        async def reread():
            return await committed(stack.bootstrap, f"{topic}-new", topic) == {0: 2}

        assert await _eventually(reread)
        assert await letters() == [purchase, junk]
    finally:
        for copier in copiers:
            await copier.stop()
        await asyncio.wait_for(asyncio.gather(*loops), timeout=15)

    async with db.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO operation_requests (object, action, target, requested_by_email) "
                "VALUES ('dead_letter', 'retry', :target, 'admin@example.com')"
            ),
            {"target": purchase.letter_id},
        )
    worker = OperationsWorker(stack.settings, db, engine, processor)
    assert await worker.execute_next()
    [row] = await seed.accruals(campaign_id=cid)
    assert row.transaction_id == good["transaction_id"]
    assert await letters() == [junk]
    [record] = await _open_letters(stack, db, processor)
    assert (dlq._id(record), dlq.letter_id(record)) == ("0:1", junk.letter_id)

    # Closed by the command by mistake: the page offers to undo it.
    assert await _dlq(stack, "close", "0:1", "--reason", "не то сообщение") == 0
    async with db.connect() as conn:
        reopenable = text("SELECT object, target FROM operation_requests_reopenable")
        assert ("dead_letter", junk.letter_id) in {tuple(r) for r in await conn.execute(reopenable)}


async def _open_letters(stack: Stack, db: Any, processor: TransactionListener) -> list[Any]:
    """As ``app.dlq list`` sees them: the topic minus ``dead_letters_closed``."""
    records = await dlq.read_topic(stack.settings)
    return await dlq.DeadLetters(stack.settings, db, processor).open(records)


async def test_refund_takes_the_cashback_back(stack, capsys):
    """The topic of refunds does not exist before the listener starts; a refund
    with an unreadable amount waits in the DLQ like a purchase does."""
    seed = stack.seed
    cid = await seed.campaign()
    offer = await seed.accepted_offer(cid)
    purchase = transaction_event(user_id=offer.user_id, amount="1000.00")
    await stack.publish(purchase)
    await stack.start_listener()
    assert len(await _wait_accruals(seed, cid, 1)) == 1

    refund = refund_event(
        transaction_id=purchase["transaction_id"], user_id=offer.user_id, amount="400.00"
    )
    await publish_avro(
        stack.bootstrap,
        stack.registry,
        stack.settings.refunds_topic,
        [refund | {"amount": "много"}, refund],
        schema="refund_event.avsc",
    )

    async def taken_back():
        return await seed.budget_spent(cid) == Decimal("30.00")

    assert await _eventually(taken_back)
    assert (await seed.accruals(campaign_id=cid))[0].cashback_amount == Decimal("30.00")
    assert await _dlq(stack, "list") == 0
    out = capsys.readouterr().out
    assert f"refund_id={refund['refund_id']}" in out and "Отложенных сообщений: 1\n" in out
    assert await _dlq(stack, "replay", "0:0") == 1
    assert "amount is not a number" in capsys.readouterr().out


async def test_purchase_that_always_fails_does_not_hold_up_the_others(stack, capsys):
    seed = stack.seed
    topic = f"{stack.settings.transactions_topic}-x2"
    stack.settings = stack.settings.model_copy(update={"transactions_topic": topic})
    await create_topic(stack.bootstrap, topic, partitions=2)
    cid = await seed.campaign()
    offers = [await seed.accepted_offer(cid) for _ in range(6)]
    bad, *others = (transaction_event(user_id=o.user_id) for o in offers)
    order: list[str] = []

    class Buggy:
        def __init__(self, engine: AccrualEngine) -> None:
            self.engine = engine

        async def accrue(self, **kwargs):
            order.append(kwargs["transaction_id"])
            if kwargs["transaction_id"] == bad["transaction_id"]:
                raise RuntimeError("ошибка в коде")
            return await self.engine.accrue(**kwargs)

    await stack.publish(bad, *others[:2], partition=0)
    await stack.publish(*others[2:], partition=1)
    await stack.start_listener(wrap=Buggy)

    rows = await _wait_accruals(seed, cid, 5)
    assert sorted(r.transaction_id for r in rows) == sorted(e["transaction_id"] for e in others)
    assert await _wait_committed(stack, 6, partitions=2) == 6
    attempts = [i for i, tx_id in enumerate(order) if tx_id == bad["transaction_id"]]
    assert len(attempts) == stack.settings.unexpected_error_attempts
    assert max(order.index(e["transaction_id"]) for e in others[2:]) < attempts[-1]
    assert min(order.index(e["transaction_id"]) for e in others[:2]) > attempts[-1]
    [dead] = await read_all(stack.bootstrap, stack.settings.dlq_topic, expect=1)
    assert "ошибка в коде (unexpected" in dict(dead.headers)["dlq.error"].decode()

    # The bug is fixed: app.dlq has the unwrapped engine.
    assert await _dlq(stack, "replay", "--all") == 0
    assert "0:0: обработано — accrued" in capsys.readouterr().out
    assert len(await seed.accruals(campaign_id=cid)) == 6


async def test_dead_letters_do_not_expire(stack):
    from aiokafka.admin.config_resource import ConfigResource, ConfigResourceType

    await publish_raw(stack.bootstrap, stack.settings.transactions_topic, b"junk")
    await stack.start_listener()
    assert await _wait_committed(stack, 1) == 1

    admin = AIOKafkaAdminClient(bootstrap_servers=stack.bootstrap)
    await admin.start()
    try:
        [response] = await admin.describe_configs(
            [ConfigResource(ConfigResourceType.TOPIC, stack.settings.dlq_topic)]
        )
    finally:
        await admin.close()
    [(_code, _message, _type, _name, entries)] = response.resources
    assert {entry[0]: entry[1] for entry in entries}["retention.ms"] == "-1"


async def test_legacy_offer_without_recommendation_id_is_not_paid(stack):
    seed = stack.seed
    cid = await seed.campaign()
    user_id = await seed.user()
    rec_id = await seed.recommendation(user_id, cid)
    key = await seed.activate(user_id, "5411", cid, None)  # pre-stage-C payload
    await stack.start_listener()
    await stack.publish(transaction_event(user_id=user_id))

    assert await _wait_committed(stack, 1) == 1
    assert await seed.accruals(campaign_id=cid) == []
    assert await seed.accruals(recommendation_id=rec_id) == []
    assert await seed.redis.get(key) is not None
    assert [r.reason for r in await seed.refusals(user_id)] == ["legacy_offer"]


async def test_postgres_outage_mid_batch_loses_no_accrual(stack, pg_outage):
    seed = stack.seed
    cid = await seed.campaign()
    offers = [await seed.accepted_offer(cid) for _ in range(6)]
    events = [transaction_event(user_id=o.user_id) for o in offers]
    await stack.publish(*events)  # one partition, one batch
    retries_before = RETRIES._value.get()
    cut = asyncio.Event()

    class CutBeforeThird:
        def __init__(self, engine: AccrualEngine) -> None:
            self.engine, self.calls = engine, 0

        async def accrue(self, **kwargs):
            self.calls += 1
            if self.calls == 3:
                await asyncio.to_thread(pg_outage.cut)
                cut.set()
            return await self.engine.accrue(**kwargs)

    await stack.start_listener(wrap=CutBeforeThird)
    await asyncio.wait_for(cut.wait(), WAIT_S)

    # Mid-batch: the done prefix is committed, the rest is not.
    assert await _wait_committed(stack, 2) == 2

    async def retried_twice():
        return RETRIES._value.get() >= retries_before + 2

    assert await _eventually(retried_twice)
    await asyncio.sleep(2)
    assert await stack.committed() == 2
    pg_outage.restore()

    rows = await _wait_accruals(seed, cid, 6)
    assert sorted(r.transaction_id for r in rows) == sorted(e["transaction_id"] for e in events)
    assert await _wait_committed(stack, 6) == 6
    assert await seed.budget_spent(cid) == Decimal("450.00")
    for offer in offers:
        assert await _key_gone(seed, offer.key)


async def test_four_listeners_twenty_purchases_never_exceed_the_daily_limit(stack):
    seed = stack.seed
    topic = f"{stack.settings.transactions_topic}-x4"
    stack.settings = stack.settings.model_copy(update={"transactions_topic": topic})
    await create_topic(stack.bootstrap, topic, partitions=4)
    cid = await seed.campaign(daily_limit="290")  # 3 × 75 fit, a 4th does not
    offers = [await seed.accepted_offer(cid) for _ in range(20)]
    listeners = [await stack.start_listener() for _ in range(4)]

    async def all_assigned():
        return all(
            lst._consumer is not None
            and [tp.topic for tp in lst._consumer.assignment()].count(topic) == 1
            for lst in listeners
        )

    assert await _eventually(all_assigned), "the group did not settle on 4 x 1 partition"
    for i, offer in enumerate(offers):
        await stack.publish(transaction_event(user_id=offer.user_id), partition=i % 4)

    assert await _wait_committed(stack, 20, partitions=4) == 20
    rows = await seed.accruals(campaign_id=cid)
    assert len(rows) == 3
    assert sum(r.cashback_amount for r in rows) == Decimal("225.00")
    assert await seed.budget_spent(cid) == Decimal("225.00")
    paid = {r.user_id for r in rows}
    refusals = {o.user_id: await seed.refusals(o.user_id) for o in offers}
    assert {uid for uid, found in refusals.items() if not found} == paid
    assert {r.reason for found in refusals.values() for r in found} == {"daily_limit_reached"}


async def test_purchase_processed_after_the_offer_and_the_campaign_ended_is_paid(stack):
    """A long outage: the purchase was made a minute before the end, and is
    read when the key has expired and the scheduler has completed the campaign."""
    seed = stack.seed
    end = datetime.now(UTC) - timedelta(minutes=20)
    cid = await seed.campaign(start=end - timedelta(days=20), end=end)
    offer = await seed.accepted_offer(cid, expires_at=end)
    await seed.redis.delete(offer.key)
    await seed.complete(cid)
    in_time = transaction_event(
        user_id=offer.user_id, transaction_date=(end - timedelta(minutes=1)).isoformat()
    )
    too_late = transaction_event(
        user_id=offer.user_id, transaction_date=(end + timedelta(minutes=1)).isoformat()
    )
    await stack.publish(too_late, in_time)

    await stack.start_listener()

    [row] = await _wait_accruals(seed, cid, 1)
    assert row.transaction_id == in_time["transaction_id"]
    assert row.recommendation_id == offer.recommendation_id
    assert await _wait_committed(stack, 2) == 2
    [published] = await read_all(stack.bootstrap, stack.settings.accruals_topic, expect=1)
    assert json.loads(published.value)["accrual_id"] == row.accrual_id


async def test_purchase_made_under_the_previous_offer_does_not_spend_the_next_one(stack):
    seed = stack.seed
    now = datetime.now(UTC)
    first_cid, second_cid = await seed.campaign(), await seed.campaign()
    first = await seed.accepted_offer(first_cid, expires_at=now - timedelta(seconds=20))
    second = await seed.accepted_offer(
        second_cid, user_id=first.user_id, accepted_at=now - timedelta(seconds=10)
    )  # takes the key over
    under_first = transaction_event(
        user_id=first.user_id, transaction_date=(now - timedelta(seconds=30)).isoformat()
    )
    await stack.publish(under_first, transaction_event(user_id=first.user_id))

    await stack.start_listener()

    [row] = await _wait_accruals(seed, first_cid, 1)
    assert row.transaction_id == under_first["transaction_id"]
    [row] = await _wait_accruals(seed, second_cid, 1)
    assert row.recommendation_id == second.recommendation_id
    assert await _key_gone(seed, second.key)
