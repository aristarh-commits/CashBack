"""TransactionListener — Kafka delivery semantics (stage C §2, B45).

A fake consumer with real seek/position semantics stands in for Kafka: what
it re-delivers after a seek is exactly what aiokafka would. The live
counterpart is tests/integration/test_listener_kafka.py.
"""

from __future__ import annotations

import asyncio
import json
import struct
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

import fastavro
import pytest
import redis.exceptions as redis_exc
from aiokafka import TopicPartition
from aiokafka.errors import CommitFailedError, IllegalStateError, KafkaConnectionError
from app import listener as mod
from app.accrual.engine import AccrualResult
from app.config import Settings
from app.listener import (
    PermanentMessageError,
    TransactionListener,
    is_outage,
    is_retryable,
    parse_transaction,
    parse_transaction_date,
)
from confluent_kafka.schema_registry.error import SchemaRegistryError
from confluent_kafka.serialization import SerializationError
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.exc import TimeoutError as SaPoolTimeout

USER = str(uuid.uuid4())
CAMPAIGN = str(uuid.uuid4())
REC = str(uuid.uuid4())
TOPIC = "transactions.raw"
REFUNDS = "transactions.refunds"
TP0 = TopicPartition(TOPIC, 0)
TP1 = TopicPartition(TOPIC, 1)


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
@dataclass
class Msg:
    partition: int
    offset: int
    value: Any
    key: Optional[bytes] = b"k"
    topic: str = TOPIC
    headers: tuple = ()


def event(**over: Any) -> dict:
    evt = {
        "transaction_id": f"tx-{uuid.uuid4().hex[:8]}",
        "user_id": USER,
        "mcc_code": "5411",
        "amount": "1500.00",
        "currency": "RUB",
        "transaction_date": "2026-10-17T15:00:00+03:00",
        "channel": "POS",
        "merchant_id": None,
        "metadata": None,
    }
    evt.update(over)
    return evt


def refund_event(**over: Any) -> dict:
    evt = {
        "refund_id": "rf-1",
        "transaction_id": "tx-1",
        "user_id": USER,
        "amount": "250.00",
        "currency": "RUB",
        "refund_date": "2026-10-18T15:00:00+03:00",
        "metadata": None,
    }
    evt.update(over)
    return evt


def msg(partition: int, offset: int, value: Any = None, **kw: Any) -> Msg:
    if value is None:
        value = event()
    if isinstance(value, dict):
        value = json.dumps(value).encode()  # FakeDeserializer: JSON stands for Avro
    return Msg(partition, offset, value, **kw)


class FakeDeserializer:
    def __init__(self) -> None:
        self.raise_for: dict[bytes, Exception] = {}

    def __call__(self, value: bytes, ctx: Any) -> Any:
        if value in self.raise_for:
            raise self.raise_for[value]
        try:
            return json.loads(value)
        except ValueError:
            raise SerializationError("Unexpected magic byte") from None


class FakeConsumer:
    """Holds the records of each partition and a position, like Kafka."""

    def __init__(self, records: list[Msg], on_drained: Any = None) -> None:
        self.records: dict[TopicPartition, list[Msg]] = {}
        for m in records:
            self.records.setdefault(TopicPartition(m.topic, m.partition), []).append(m)
        self.position = {tp: msgs[0].offset for tp, msgs in self.records.items()}
        self.on_drained = on_drained
        self.commits: list[dict] = []
        self.seeks: list[tuple] = []
        self.commit_error: Optional[Exception] = None
        self.seek_error: Optional[Exception] = None
        self.pause_error: Optional[Exception] = None
        self.paused: set[TopicPartition] = set()
        self.started = self.stopped = False
        self.polls = 0

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def getmany(self, timeout_ms: int = 0, max_records: Optional[int] = None):
        self.polls += 1
        batch = {}
        for tp, msgs in self.records.items():
            if tp in self.paused:
                continue
            pending = [m for m in msgs if m.offset >= self.position[tp]]
            if pending:
                batch[tp] = pending
                self.position[tp] = pending[-1].offset + 1
        if not batch and self.on_drained is not None:
            self.on_drained()
        return batch

    async def commit(self, offsets: dict) -> None:
        if self.commit_error is not None:
            raise self.commit_error
        self.commits.append(dict(offsets))

    def seek(self, tp: TopicPartition, offset: int) -> None:
        if self.seek_error is not None:
            raise self.seek_error
        self.seeks.append((tp, offset))
        self.position[tp] = offset

    def pause(self, tp: TopicPartition) -> None:
        if self.pause_error is not None:
            raise self.pause_error
        self.paused.add(tp)

    def resume(self, tp: TopicPartition) -> None:
        if self.pause_error is not None:
            raise self.pause_error
        self.paused.discard(tp)


class FakeRedis:
    def __init__(self, offers: Optional[dict[str, Any]] = None) -> None:
        self.offers = (
            offers
            if offers is not None
            else {
                f"accepted_offers:{USER}:5411": json.dumps(
                    {
                        "campaign_id": CAMPAIGN,
                        "recommendation_id": REC,
                        "accepted_at": "2026-10-17T11:00:00+00:00",
                        "activation_id": "a",
                    }
                )
            }
        )
        self.error: Optional[Exception] = None

    async def get(self, key: str) -> Any:
        if self.error is not None:
            raise self.error
        return self.offers.get(key)


@dataclass
class FakeEngine:
    outcomes: list[Any] = field(default_factory=list)  # exceptions or results
    calls: list[dict] = field(default_factory=list)
    past_offer: Optional[tuple[str, str]] = None  # what Postgres finds
    lookups: list[dict] = field(default_factory=list)
    refunds: list[dict] = field(default_factory=list)
    refund_outcome: str = "refund_applied"
    refusals: list[dict] = field(default_factory=list)

    async def record_refusal(self, **kwargs: Any) -> None:
        self.refusals.append(kwargs)

    async def refund(self, **kwargs: Any) -> str:
        self.refunds.append(kwargs)
        return self.refund_outcome

    async def find_offer(self, **kwargs: Any) -> Optional[tuple[str, str]]:
        self.lookups.append(kwargs)
        return self.past_offer

    async def accrue(self, **kwargs: Any) -> AccrualResult:
        self.calls.append(kwargs)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return AccrualResult(accrual_id=uuid.uuid4(), cashback_amount=Decimal("75"))


class FakeProducer:
    def __init__(self, fail: Optional[Exception] = None) -> None:
        self.fail = fail
        self.sent: list[dict] = []
        self.started = self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_and_wait(
        self, topic: str, value: Any = None, key: Any = None, headers: Any = None
    ) -> None:
        if self.fail is not None:
            raise self.fail
        self.sent.append({"topic": topic, "value": value, "key": key, "headers": dict(headers)})


def settings(**over: Any) -> Settings:
    return Settings(
        transactions_topic=TOPIC, retry_backoff_initial_s=1.0, retry_backoff_max_s=30.0, **over
    )


def make(
    records: list[Msg],
    *,
    engine: Optional[FakeEngine] = None,
    redis: Optional[FakeRedis] = None,
    dlq: Optional[FakeProducer] = None,
):
    lst = TransactionListener(
        settings(), engine or FakeEngine(), redis or FakeRedis(), dlq_producer=dlq or FakeProducer()
    )
    consumer = FakeConsumer(records, on_drained=lst._stop.set)
    lst._consumer = consumer
    lst._deserializer = FakeDeserializer()
    lst._registry = FakeRegistry()
    lst._dlq_topic_ready = True
    return lst, consumer


async def one_batch(lst: TransactionListener, consumer: FakeConsumer) -> bool:
    return await lst._process_batch(await consumer.getmany())


def retryable_db_error(sqlstate: str = "40P01") -> DBAPIError:
    return OperationalError("SELECT 1", {}, _PgError(sqlstate))


class _PgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"pg error {sqlstate}")
        self.sqlstate = sqlstate


# ---------------------------------------------------------------------------
# consumer configuration
# ---------------------------------------------------------------------------
async def test_accrual_group_starts_from_the_earliest_offset(monkeypatch):
    created: dict[str, Any] = {}

    class Consumer(FakeConsumer):
        def __init__(self, *topics: str, **kwargs: Any) -> None:
            super().__init__([])
            created.update(kwargs, topics=topics)

    monkeypatch.setattr(mod, "AIOKafkaConsumer", Consumer)
    registry: dict[str, Any] = {}
    monkeypatch.setattr(mod, "SchemaRegistryClient", registry.update)
    monkeypatch.setattr(mod, "AvroDeserializer", lambda registry: FakeDeserializer())
    cfg = settings()
    cfg.schema_registry_url = "https://registry"
    cfg.schema_registry_username, cfg.schema_registry_password = "reader", SecretStr("p:w")
    cfg.tls_ca_file = "/ca.crt"
    lst = TransactionListener(cfg, FakeEngine(), FakeRedis())
    ensured: list[str] = []

    async def ensure(topic: str, config: Any = None) -> bool:
        ensured.append(topic)
        return True

    monkeypatch.setattr(lst, "_ensure_topic", ensure)

    await lst.start()
    await lst.start()  # a restart of the loop

    assert ensured == [REFUNDS]  # it need not exist yet; once is enough
    assert created["auto_offset_reset"] == "earliest"
    assert created["enable_auto_commit"] is False
    assert created["group_id"] == "cashback-accrual-group"
    assert created["topics"] == (TOPIC, REFUNDS)
    assert lst._consumer.started
    assert registry == {
        "url": "https://registry",
        "ssl.ca.location": "/ca.crt",
        "basic.auth.user.info": "reader:p:w",
    }


# ---------------------------------------------------------------------------
# happy path and business skips — committed
# ---------------------------------------------------------------------------
async def test_purchase_with_an_accepted_offer_is_accrued_at_the_transaction_time():
    engine = FakeEngine()
    m = msg(0, 7, event(transaction_id="tx-a", amount=" 1500.00 ", mcc_code="5411 "))
    lst, consumer = make([m], engine=engine)

    assert await one_batch(lst, consumer)

    [call] = engine.calls
    assert call == {
        "user_id": USER,
        "campaign_id": CAMPAIGN,
        "recommendation_id": REC,
        "transaction_id": "tx-a",
        "mcc": "5411",
        "amount": Decimal("1500.00"),
        "transaction_at": datetime(2026, 10, 17, 12, 0, tzinfo=UTC),
    }
    assert consumer.commits == [{TP0: 8}]


async def test_refund_goes_to_the_engine_and_is_committed():
    engine = FakeEngine()
    lst, consumer = make([msg(0, 3, refund_event(), topic=REFUNDS)], engine=engine)

    assert await one_batch(lst, consumer)

    assert engine.refunds == [
        {
            "refund_id": "rf-1",
            "transaction_id": "tx-1",
            "user_id": USER,
            "amount": Decimal("250.00"),
            "refunded_at": datetime(2026, 10, 18, 12, 0, tzinfo=UTC),
        }
    ]
    assert engine.calls == []
    assert consumer.commits == [{TopicPartition(REFUNDS, 0): 4}]


@pytest.mark.parametrize(
    ("over", "error"),
    [
        ({"refund_id": " "}, "refund_id"),
        ({"amount": "0"}, "not positive"),
        ({"amount": "-5"}, "not positive"),
        ({"amount": "NaN"}, "not finite"),
        ({"user_id": "42"}, "not a UUID"),
        ({"refund_date": "вчера"}, "refund_date"),
    ],
)
async def test_refund_that_cannot_be_applied_is_dead_lettered(over, error):
    engine, dlq = FakeEngine(), FakeProducer()
    lst, consumer = make([msg(0, 0, refund_event(**over), topic=REFUNDS)], engine=engine, dlq=dlq)
    assert await one_batch(lst, consumer)
    assert engine.refunds == []
    [sent] = dlq.sent
    assert error in sent["headers"]["dlq.error"].decode()
    assert sent["headers"]["dlq.source.topic"] == REFUNDS.encode()


async def test_refund_of_somebody_elses_purchase_is_dead_lettered():
    dlq = FakeProducer()
    lst, consumer = make(
        [msg(0, 0, refund_event(), topic=REFUNDS)],
        engine=FakeEngine(refund_outcome="refund_mismatch"),
        dlq=dlq,
    )
    assert await one_batch(lst, consumer)
    assert "another customer" in dlq.sent[0]["headers"]["dlq.error"].decode()


@pytest.mark.parametrize(
    "offers,outcome",
    [
        ({}, "no_offer"),
        ({f"accepted_offers:{USER}:5411": json.dumps({"campaign_id": CAMPAIGN})}, "legacy_offer"),
        ({f"accepted_offers:{USER}:5411": "{not json"}, "bad_offer"),
        ({f"accepted_offers:{USER}:5411": "[1, 2]"}, "bad_offer"),
        (
            {
                f"accepted_offers:{USER}:5411": json.dumps(
                    {"campaign_id": CAMPAIGN, "recommendation_id": "nope"}
                )
            },
            "bad_offer",
        ),
        (
            {
                f"accepted_offers:{USER}:5411": json.dumps(
                    {"campaign_id": "nope", "recommendation_id": REC}
                )
            },
            "bad_offer",
        ),
    ],
    ids=["no-key", "legacy", "not-json", "not-object", "bad-rid", "bad-campaign"],
)
async def test_purchase_without_a_usable_offer_is_not_accrued(offers, outcome):
    engine = FakeEngine()
    lst, consumer = make([msg(0, 0)], engine=engine, redis=FakeRedis(offers))

    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == outcome
    # No offer — nothing to explain; an unusable one is recorded without its ids.
    assert [(r["reason"], r["campaign_id"], r["recommendation_id"]) for r in engine.refusals] == (
        [] if outcome == "no_offer" else [(outcome, None, None)]
    )
    assert await one_batch(lst, consumer)
    assert engine.calls == []
    assert consumer.commits == [{TP0: 1}]


def _made(seconds_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).isoformat()


async def test_late_purchase_without_a_key_is_paid_by_the_offer_that_covered_it():
    """The key expired while the purchase waited in Kafka."""
    engine = FakeEngine(past_offer=(REC, CAMPAIGN))
    made = _made(3600)
    m = msg(0, 0, event(transaction_id="tx-late", transaction_date=made))
    lst, consumer = make([m], engine=engine, redis=FakeRedis({}))

    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "accrued"

    at = datetime.fromisoformat(made)
    assert engine.lookups == [{"user_id": USER, "mcc": "5411", "transaction_at": at}]
    [call] = engine.calls
    assert (call["recommendation_id"], call["campaign_id"]) == (REC, CAMPAIGN)
    assert (call["transaction_id"], call["transaction_at"]) == ("tx-late", at)


@pytest.mark.parametrize("late", [True, False])
async def test_postgres_is_asked_only_about_purchases_old_enough(late):
    """Most purchases have no offer: they must cost one Redis read."""
    engine = FakeEngine()
    m = msg(0, 0, event(transaction_date=_made(61 if late else 50)))
    lst, consumer = make([m], engine=engine, redis=FakeRedis({}))

    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "no_offer"
    assert len(engine.lookups) == (1 if late else 0)
    assert engine.calls == []


async def test_purchase_older_than_the_offer_in_the_key_is_paid_by_the_previous_one():
    """O1 ended, the customer accepted O2 — and only then the purchase made
    under O1 is processed. Its age does not matter."""
    previous = (str(uuid.uuid4()), str(uuid.uuid4()))
    engine = FakeEngine(
        [AccrualResult(skipped_reason="accepted_after_purchase")], past_offer=previous
    )
    lst, consumer = make([msg(0, 0, event(transaction_date=_made(2)))], engine=engine)

    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "accrued"
    assert [(c["recommendation_id"], c["campaign_id"]) for c in engine.calls] == [
        (REC, CAMPAIGN),
        previous,
    ]
    assert engine.refusals == []


async def test_purchase_before_the_first_accept_stays_unpaid():
    engine = FakeEngine([AccrualResult(skipped_reason="accepted_after_purchase")])
    lst, consumer = make([msg(0, 0)], engine=engine)

    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "accepted_after_purchase"
    assert len(engine.lookups) == 1 and len(engine.calls) == 1
    assert [r["reason"] for r in engine.refusals] == ["accepted_after_purchase"]


async def test_purchase_dated_in_the_future_is_set_aside():
    """With or without an offer, and nothing is looked up or paid."""
    for offers in (None, {}):
        engine, dlq = FakeEngine(), FakeProducer()
        lst, consumer = make(
            [msg(0, 0, event(transaction_date=_made(-360)))],
            engine=engine,
            redis=FakeRedis(offers),
            dlq=dlq,
        )
        assert await one_batch(lst, consumer)
        [sent] = dlq.sent
        assert b"transaction_date is in the future" in sent["headers"]["dlq.error"]
        assert engine.calls == [] and engine.lookups == []
        assert consumer.commits == [{TP0: 1}]


async def test_clock_a_little_ahead_is_forgiven():
    lst, consumer = make([msg(0, 0, event(transaction_date=_made(-240)))])
    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "accrued"


async def test_late_purchase_of_a_user_id_that_is_not_a_uuid_has_no_offer():
    engine = FakeEngine()
    lst, consumer = make([msg(0, 0, event(user_id="u-1"))], engine=engine, redis=FakeRedis({}))
    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "no_offer"
    assert engine.lookups == []


async def test_failed_lookup_is_retried_not_committed():
    class Down(FakeEngine):
        async def find_offer(self, **kwargs: Any) -> None:
            raise retryable_db_error("08006")

    lst, consumer = make([msg(0, 0)], engine=Down(), redis=FakeRedis({}))
    assert await one_batch(lst, consumer) is False
    assert consumer.commits == [] and consumer.seeks == [(TP0, 0)]


async def test_refusal_of_the_engine_is_the_outcome_and_is_kept_for_support():
    skipped = AccrualResult(skipped_reason="not_eligible", metadata={"causes": ["consent"]})
    engine = FakeEngine([skipped])
    purchase = event(transaction_date=_made(5))
    lst, consumer = make([msg(0, 0, purchase)], engine=engine)
    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "not_eligible"
    [refusal] = engine.refusals
    assert refusal == {
        "transaction_id": purchase["transaction_id"],
        "user_id": USER,
        "campaign_id": CAMPAIGN,
        "recommendation_id": REC,
        "mcc": "5411",
        "amount": Decimal(purchase["amount"]),
        "transaction_at": datetime.fromisoformat(purchase["transaction_date"]),
        "reason": "not_eligible",
        "causes": ["consent"],
    }


async def test_purchase_that_is_already_paid_is_not_a_refusal():
    engine = FakeEngine([AccrualResult(skipped_reason="duplicate")])
    lst, consumer = make([msg(0, 0)], engine=engine)
    assert await lst.process(TOPIC, consumer.records[TP0][0].value) == "duplicate"
    assert engine.refusals == []


async def test_refusal_that_cannot_be_written_is_retried():
    class Down(FakeEngine):
        async def record_refusal(self, **kwargs: Any) -> None:
            raise retryable_db_error("08006")

    engine = Down([AccrualResult(skipped_reason="offer_expired")])
    lst, consumer = make([msg(0, 0)], engine=engine)
    assert await one_batch(lst, consumer) is False
    assert consumer.commits == [] and consumer.seeks == [(TP0, 0)]


# ---------------------------------------------------------------------------
# retryable failures — not committed, sought back, backoff
# ---------------------------------------------------------------------------
async def test_retryable_failure_commits_the_prefix_and_seeks_back():
    engine = FakeEngine([AccrualResult(accrual_id=uuid.uuid4()), retryable_db_error()])
    records = [msg(0, 10), msg(0, 11), msg(0, 12), msg(1, 5), msg(1, 6)]
    lst, consumer = make(records, engine=engine)

    assert await one_batch(lst, consumer) is False

    assert consumer.commits == [{TP0: 11}]  # offset 10 done, 11 failed
    assert consumer.seeks == [(TP0, 11), (TP1, 5)]  # nothing skipped
    assert len(engine.calls) == 2  # 12, 5, 6 not touched
    # the next poll re-delivers exactly the unprocessed records
    again = await consumer.getmany()
    assert {tp: [m.offset for m in ms] for tp, ms in again.items()} == {TP0: [11, 12], TP1: [5, 6]}


async def test_failure_in_a_later_partition_keeps_the_earlier_ones_committed():
    engine = FakeEngine(
        [
            AccrualResult(accrual_id=uuid.uuid4()),
            AccrualResult(accrual_id=uuid.uuid4()),
            ConnectionRefusedError("pg down"),
        ]
    )
    lst, consumer = make([msg(0, 3), msg(0, 4), msg(1, 9)], engine=engine)

    assert await one_batch(lst, consumer) is False

    assert consumer.commits == [{TP0: 5}]
    assert consumer.seeks == [(TP1, 9)]


async def test_redis_outage_is_retried():
    redis = FakeRedis()
    redis.error = redis_exc.ConnectionError("redis down")
    lst, consumer = make([msg(0, 0)], redis=redis)

    assert await one_batch(lst, consumer) is False
    assert consumer.commits == []
    assert consumer.seeks == [(TP0, 0)]


async def test_schema_registry_outage_is_retried():
    lst, consumer = make([msg(0, 0)])
    value = consumer.records[TP0][0].value
    lst._deserializer.raise_for[value] = ConnectionError("registry down")

    assert await one_batch(lst, consumer) is False
    assert consumer.seeks == [(TP0, 0)]


async def test_run_backs_off_exponentially_and_recovers_without_losing_a_message():
    failures = [retryable_db_error("08006") for _ in range(7)]
    engine = FakeEngine(failures)
    lst, consumer = make([msg(0, 0), msg(0, 1)], engine=engine)
    pauses: list[float] = []

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    lst._pause = pause
    lst.start = _noop  # consumer injected

    await lst.run()

    assert pauses == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert [c["transaction_id"] for c in engine.calls[-2:]] == [
        json.loads(consumer.records[TP0][0].value)["transaction_id"],
        json.loads(consumer.records[TP0][1].value)["transaction_id"],
    ]
    assert consumer.commits[-1] == {TP0: 2}
    assert lst._retry_delay == 1.0  # reset after success
    assert consumer.stopped


async def _noop() -> None:
    return None


# ---------------------------------------------------------------------------
# permanent failures — DLQ, then committed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "value,error",
    [
        (b"garbage", "wire format"),
        (event(transaction_date="yesterday"), "transaction_date"),
        (event(transaction_date=""), "transaction_date"),
        ({k: v for k, v in event().items() if k != "transaction_date"}, "transaction_date"),
        (event(user_id=""), "user_id"),
        (event(amount="12,50"), "amount"),
        (event(amount="NaN"), "amount"),
        (event(user_id="not-a-uuid"), "user_id"),
        ([1, 2, 3], "Avro record"),
    ],
    ids=[
        "undecodable",
        "bad-date",
        "empty-date",
        "no-date",
        "no-user",
        "bad-amount",
        "nan-amount",
        "user-not-uuid",
        "not-a-record",
    ],
)
async def test_permanent_failure_goes_to_the_dlq_and_is_committed(value, error):
    dlq = FakeProducer()
    if isinstance(value, dict) and value.get("user_id") == "not-a-uuid":
        redis = FakeRedis(
            {
                "accepted_offers:not-a-uuid:5411": json.dumps(
                    {"campaign_id": CAMPAIGN, "recommendation_id": REC}
                )
            }
        )
    else:
        redis = FakeRedis()
    raw = value if isinstance(value, bytes) else json.dumps(value).encode()
    m = Msg(0, 41, raw, key=b"user-key", headers=(("trace", b"t1"),))
    lst, consumer = make([m], dlq=dlq, redis=redis)

    assert await one_batch(lst, consumer)

    [sent] = dlq.sent
    assert sent["topic"] == "transactions.accrual.dlq"
    assert sent["value"] == raw and sent["key"] == b"user-key"
    assert error.encode() in sent["headers"]["dlq.error"]
    assert sent["headers"]["trace"] == b"t1"
    assert sent["headers"]["dlq.source.topic"] == TOPIC.encode()
    assert sent["headers"]["dlq.source.partition"] == b"0"
    assert sent["headers"]["dlq.source.offset"] == b"41"
    assert sent["headers"]["dlq.consumer.group"] == b"cashback-accrual-group"
    assert consumer.commits == [{TP0: 42}]


async def test_data_error_from_postgres_is_dead_lettered():
    engine = FakeEngine([DBAPIError("INSERT", {}, _PgError("22001"))])  # too long
    dlq = FakeProducer()
    lst, consumer = make([msg(0, 0)], engine=engine, dlq=dlq)

    assert await one_batch(lst, consumer)
    assert len(dlq.sent) == 1
    assert consumer.commits == [{TP0: 1}]


async def test_failed_dlq_publish_is_retried_not_committed():
    lst, consumer = make(
        [msg(0, 0, b"junk"), msg(0, 1)], dlq=FakeProducer(fail=KafkaConnectionError())
    )

    assert await one_batch(lst, consumer) is False
    assert consumer.commits == []
    assert consumer.seeks == [(TP0, 0)]


# ---------------------------------------------------------------------------
# commit / seek failures (rebalance) are not fatal
# ---------------------------------------------------------------------------
async def test_commit_failure_is_logged_and_the_loop_goes_on():
    lst, consumer = make([msg(0, 0), msg(0, 1)])
    consumer.commit_error = CommitFailedError("rebalanced")
    before = mod.COMMIT_FAILURES._value.get()

    assert await one_batch(lst, consumer) is True
    assert mod.COMMIT_FAILURES._value.get() == before + 1

    lst.start = _noop
    consumer.position[TP0] = 0  # more to read
    await lst.run()  # does not raise
    assert consumer.stopped


async def test_seek_on_a_revoked_partition_is_not_fatal():
    engine = FakeEngine([ConnectionRefusedError("pg down")])
    lst, consumer = make([msg(0, 0)], engine=engine)
    consumer.seek_error = IllegalStateError("No current assignment")

    assert await one_batch(lst, consumer) is False


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------
async def test_stop_closes_the_consumer_and_an_owned_dlq_producer(monkeypatch):
    producer = FakeProducer()
    monkeypatch.setattr(mod, "AIOKafkaProducer", lambda **kw: producer)
    lst = TransactionListener(settings(), FakeEngine(), FakeRedis())
    lst._consumer = consumer = FakeConsumer([])
    lst._dlq_topic_ready = True
    assert await lst._dlq() is producer and producer.started

    await lst.stop()

    assert lst._stop.is_set()
    assert consumer.stopped and producer.stopped
    assert lst._consumer is None and lst._dlq_producer is None


async def test_crashed_run_closes_the_consumer_but_can_be_restarted(monkeypatch):
    lst, consumer = make([msg(0, 0)])

    async def boom(**_: Any):
        raise KafkaConnectionError()

    consumer.getmany = boom
    lst.start = _noop
    with pytest.raises(KafkaConnectionError):
        await lst.run()
    assert consumer.stopped
    assert not lst._stop.is_set()  # the supervisor may run it again


async def test_injected_dlq_producer_is_not_closed_by_the_listener():
    dlq = FakeProducer()
    lst, consumer = make([], dlq=dlq)
    await lst.stop()
    assert not dlq.stopped


# ---------------------------------------------------------------------------
# DLQ topic on demand
# ---------------------------------------------------------------------------
class FakeAdmin:
    def __init__(self, errors: list[tuple] | None = None, fail: Optional[Exception] = None) -> None:
        self.errors = errors or []
        self.fail = fail
        self.created: list[Any] = []
        self.closed = False

    async def start(self) -> None:
        if self.fail is not None:
            raise self.fail

    async def create_topics(self, topics: list[Any]):
        self.created.extend(topics)
        return type("Resp", (), {"topic_errors": self.errors})()

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("code,ready", [(0, True), (36, True), (41, False)])
async def test_dlq_topic_is_created_on_demand(monkeypatch, code, ready):
    admin = FakeAdmin([("transactions.accrual.dlq", code, None)])
    monkeypatch.setattr(mod, "AIOKafkaAdminClient", lambda **kw: admin)
    lst = TransactionListener(
        settings(dlq_replication_factor=3), FakeEngine(), FakeRedis(), dlq_producer=FakeProducer()
    )

    await lst._dlq()

    [topic] = admin.created
    assert (topic.name, topic.num_partitions, topic.replication_factor) == (
        "transactions.accrual.dlq",
        1,
        3,
    )
    # The only copy of the purchase must not expire (broker default: 7 days).
    assert topic.topic_configs == {"retention.ms": "-1"}
    assert lst._dlq_topic_ready is ready and admin.closed


async def test_dlq_publish_is_attempted_when_the_topic_cannot_be_created(monkeypatch):
    monkeypatch.setattr(
        mod, "AIOKafkaAdminClient", lambda **kw: FakeAdmin(fail=KafkaConnectionError())
    )
    dlq = FakeProducer()
    lst, consumer = make([msg(0, 0, b"junk")], dlq=dlq)
    lst._dlq_topic_ready = False

    assert await one_batch(lst, consumer)
    assert len(dlq.sent) == 1 and lst._dlq_topic_ready is False


# ---------------------------------------------------------------------------
# unexpected failures — a bug that one purchase runs into
# ---------------------------------------------------------------------------
class Clock:
    """The loop's time, moved by hand."""

    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(mod.asyncio, "get_running_loop", lambda: self)

    def time(self) -> float:
        return self.now


class BuggyEngine(FakeEngine):
    """Fails with ``error`` on the purchases named in ``bad``, every time."""

    def __init__(self, *bad: str, error: Optional[Exception] = None) -> None:
        super().__init__()
        self.bad, self.error = set(bad), error or RuntimeError("bug")

    async def accrue(self, **kwargs: Any) -> AccrualResult:
        result = await super().accrue(**kwargs)
        if kwargs["transaction_id"] in self.bad:
            raise self.error
        return result

    @property
    def seen(self) -> list[str]:
        return [call["transaction_id"] for call in self.calls]


def tx(partition: int, offset: int, tx_id: str) -> Msg:
    return msg(partition, offset, event(transaction_id=tx_id))


async def test_unexpected_failure_holds_only_its_own_partition(monkeypatch):
    clock = Clock(monkeypatch)
    engine = BuggyEngine("bad")
    lst, consumer = make(
        [tx(0, 5, "ok"), tx(0, 6, "bad"), tx(0, 7, "behind"), tx(1, 1, "other")], engine=engine
    )

    assert await one_batch(lst, consumer)  # not an outage: the loop does not pause

    assert engine.seen == ["ok", "bad", "other"]
    assert consumer.commits == [{TP0: 6, TP1: 2}]
    assert consumer.seeks == [(TP0, 6)] and consumer.paused == {TP0}
    clock.now += 0.9
    lst._resume_due()
    assert consumer.paused == {TP0}
    clock.now += 0.2
    lst._resume_due()
    assert consumer.paused == set()
    again = await consumer.getmany()
    assert {tp: [m.offset for m in ms] for tp, ms in again.items()} == {TP0: [6, 7]}


async def test_unexpected_failure_is_dead_lettered_after_five_attempts(monkeypatch):
    clock = Clock(monkeypatch)
    dlq, engine = FakeProducer(), BuggyEngine("bad")
    lst, consumer = make([tx(0, 6, "bad"), tx(0, 7, "behind")], engine=engine, dlq=dlq)
    before = mod.PROCESSED.labels(outcome="dead_lettered")._value.get()
    waits = []

    for _ in range(4):
        assert await one_batch(lst, consumer)
        assert dlq.sent == [] and consumer.commits == []
        waits.append(lst._stuck[TP0].resume_at - clock.now)
        clock.now += waits[-1]
        lst._resume_due()
    assert await one_batch(lst, consumer)

    assert waits == [1.0, 2.0, 4.0, 8.0]
    assert engine.seen == ["bad"] * 5 + ["behind"]
    assert consumer.commits == [{TP0: 8}] and consumer.paused == set() and lst._stuck == {}
    [dead] = dlq.sent
    assert dead["value"] == consumer.records[TP0][0].value
    assert dead["headers"]["dlq.error"] == (
        b"RuntimeError: bug (unexpected, gave up after 5 attempts)"
    )
    assert mod.PROCESSED.labels(outcome="dead_lettered")._value.get() == before + 1


async def test_every_message_has_its_own_attempts(monkeypatch):
    Clock(monkeypatch)
    dlq, engine = FakeProducer(), BuggyEngine("a", "b")
    lst, consumer = make([tx(0, 0, "a"), tx(0, 1, "b")], engine=engine, dlq=dlq)

    for _ in range(9):
        consumer.paused.clear()
        await one_batch(lst, consumer)

    assert engine.seen == ["a"] * 5 + ["b"] * 5  # the 5th batch dead-letters a, tries b
    assert len(dlq.sent) == 2


async def test_attempts_after_a_rebalance_belong_to_the_new_offset(monkeypatch):
    """The partition came back from another replica, past the message it was stuck on."""
    Clock(monkeypatch)
    dlq = FakeProducer()
    lst, consumer = make([tx(0, 3, "bad")], engine=BuggyEngine("bad"), dlq=dlq)
    lst._stuck[TP0] = mod._Stuck(offset=2, attempts=4)

    assert await one_batch(lst, consumer)

    assert dlq.sent == [] and lst._stuck[TP0].attempts == 1


async def test_outage_is_never_dead_lettered_and_does_not_count(monkeypatch):
    Clock(monkeypatch)
    dlq, engine = FakeProducer(), BuggyEngine("bad", error=retryable_db_error("08006"))
    lst, consumer = make([tx(0, 0, "bad"), tx(1, 0, "other")], engine=engine, dlq=dlq)

    for _ in range(50):
        assert await one_batch(lst, consumer) is False  # the loop pauses as a whole
    engine.error = RuntimeError("bug")
    assert await one_batch(lst, consumer)

    assert dlq.sent == [] and lst._stuck[TP0].attempts == 1
    assert engine.seen == ["bad"] * 51 + ["other"]


async def test_given_up_message_is_kept_until_the_dlq_accepts_it(monkeypatch):
    Clock(monkeypatch)
    dlq = FakeProducer(fail=KafkaConnectionError())
    lst, consumer = make([tx(0, 0, "bad")], engine=BuggyEngine("bad"), dlq=dlq)
    lst._stuck[TP0] = mod._Stuck(offset=0, attempts=4)

    assert await one_batch(lst, consumer) is False
    assert consumer.commits == [] and consumer.seeks == [(TP0, 0)]
    dlq.fail = None
    assert await one_batch(lst, consumer)
    assert len(dlq.sent) == 1 and consumer.commits == [{TP0: 1}]


async def test_unexpected_failure_of_the_dlq_publish_loses_nothing(monkeypatch):
    Clock(monkeypatch)
    dlq = FakeProducer(fail=RuntimeError("bug in the producer"))
    lst, consumer = make([msg(0, 0, b"junk"), tx(1, 0, "other")], dlq=dlq)

    for _ in range(8):
        consumer.paused.clear()
        assert await one_batch(lst, consumer)

    assert consumer.commits[0] == {TP1: 1} and not any(TP0 in c for c in consumer.commits)
    assert consumer.position[TP0] == 0


async def test_partition_revoked_while_held_is_not_fatal(monkeypatch):
    clock = Clock(monkeypatch)
    lst, consumer = make([tx(0, 0, "bad")], engine=BuggyEngine("bad"))
    consumer.pause_error = IllegalStateError("No current assignment for partition")

    assert await one_batch(lst, consumer)
    clock.now += 60
    lst._resume_due()

    assert lst._stuck[TP0].resume_at is None


async def test_run_goes_past_a_purchase_that_always_fails():
    dlq, engine = FakeProducer(), BuggyEngine("bad")
    lst, consumer = make([tx(0, 0, "bad"), tx(0, 1, "behind"), tx(1, 0, "other")], engine=engine)
    lst._dlq_producer = dlq
    lst._settings = settings().model_copy(update={"retry_backoff_initial_s": 0.01})
    lst.start = _noop  # consumer injected
    consumer.on_drained = lambda: consumer.position[TP0] == 2 and lst._stop.set()
    getmany = consumer.getmany

    async def polling(**kwargs: Any) -> dict:
        await asyncio.sleep(0.001)
        return await getmany(**kwargs)

    consumer.getmany = polling

    await asyncio.wait_for(lst.run(), 5)

    assert engine.seen == ["bad", "other"] + ["bad"] * 4 + ["behind"]
    assert len(dlq.sent) == 1


# ---------------------------------------------------------------------------
# error classification
# ---------------------------------------------------------------------------
PERMANENT, OUTAGE, UNEXPECTED = "permanent", "outage", "unexpected"


@pytest.mark.parametrize(
    "exc,kind",
    [
        (PermanentMessageError("bad"), PERMANENT),
        (OperationalError("q", {}, _PgError("40P01")), OUTAGE),  # deadlock
        (OperationalError("q", {}, _PgError("40001")), OUTAGE),  # serialization failure
        (OperationalError("q", {}, _PgError("08006")), OUTAGE),  # connection failure
        (DBAPIError("q", {}, _PgError("0A000")), OUTAGE),  # cached plan after a migration
        (DBAPIError("q", {}, _PgError("25006")), OUTAGE),  # read-only standby
        (DBAPIError("q", {}, _PgError("28P01")), OUTAGE),  # password rotated
        (DBAPIError("q", {}, _PgError("53300")), OUTAGE),  # too many connections
        (DBAPIError("q", {}, _PgError("55000")), OUTAGE),  # db not accepting conns
        (DBAPIError("q", {}, _PgError("57P01")), OUTAGE),  # admin shutdown
        (DBAPIError("q", {}, _PgError("42883")), OUTAGE),  # function missing: deploy
        (DBAPIError("q", {}, Exception("connection is closed")), OUTAGE),  # the driver
        (DBAPIError("q", {}, _PgError("22P02")), PERMANENT),  # invalid text
        (DBAPIError("q", {}, _PgError("23503")), PERMANENT),  # FK violation
        (DBAPIError("q", {}, _PgError("P0001")), UNEXPECTED),  # RAISE in a trigger
        (SaPoolTimeout("QueuePool limit"), OUTAGE),
        (ConnectionRefusedError(), OUTAGE),
        (TimeoutError(), OUTAGE),
        (redis_exc.ConnectionError(), OUTAGE),
        (redis_exc.TimeoutError(), OUTAGE),
        (redis_exc.ReadOnlyError("READONLY replica"), OUTAGE),
        (redis_exc.ResponseError("WRONGTYPE Operation against a key"), PERMANENT),
        (KafkaConnectionError(), OUTAGE),
        (SchemaRegistryError(503, 50301, "down"), OUTAGE),
        (RuntimeError("unexpected"), UNEXPECTED),
        (KeyError("campaign_id"), UNEXPECTED),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else str(v),
)
def test_failures_are_told_apart(exc, kind):
    assert is_retryable(exc) is (kind != PERMANENT)
    assert is_outage(exc) is (kind == OUTAGE)


def test_outage_is_found_through_the_cause_chain():
    try:
        try:
            raise ConnectionResetError("peer")
        except ConnectionResetError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert is_outage(outer) is True


def test_sqlstate_is_found_through_the_cause_chain():
    try:
        try:
            raise _PgError("23505")
        except _PgError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert is_retryable(outer) is False


# ---------------------------------------------------------------------------
# decoding (Avro wire format) — permanent vs transient
# ---------------------------------------------------------------------------
_SCHEMA = {"type": "record", "name": "T", "fields": [{"name": "a", "type": "string"}]}


def _wire(schema_id: int, body: bytes) -> bytes:
    return b"\x00" + struct.pack(">I", schema_id) + body


def _avro(record: dict) -> bytes:
    import io

    buf = io.BytesIO()
    fastavro.schemaless_writer(buf, fastavro.parse_schema(_SCHEMA), record)
    return buf.getvalue()


class FakeRegistry:
    def __init__(self, error: Optional[Exception] = None, references: Any = None):
        self.error = error
        self.references = references

    def get_schema(self, schema_id: int):
        if self.error is not None:
            raise self.error
        return type("S", (), {"schema_str": json.dumps(_SCHEMA), "references": self.references})()


def _decoder(error: Exception, registry: Optional[FakeRegistry] = None):
    lst = TransactionListener(settings(), FakeEngine(), FakeRedis())

    def deserializer(value: Any, ctx: Any) -> Any:
        raise error

    lst._deserializer = deserializer
    lst._registry = registry or FakeRegistry()
    return lst


class HttpxLikeError(Exception):
    pass


HttpxLikeError.__module__ = "httpx._exceptions"


@pytest.mark.parametrize(
    "value,error,registry,permanent",
    [
        (b"{json}", SerializationError("bad magic"), None, "wire format"),
        (b"\x00\x00", SerializationError("short"), None, "wire format"),
        ("text", SerializationError("not bytes"), None, "not bytes"),
        (_wire(7, b"\xff\xff\xff"), SerializationError("eof"), None, "does not decode"),
        (_wire(7, _avro({"a": "x"})), SerializationError("??"), None, None),
        (
            _wire(7, b""),
            SchemaRegistryError(404, 40403, "Schema not found"),
            None,
            "unknown schema id",
        ),
        (_wire(7, b""), SchemaRegistryError(500, 50001, "boom"), None, None),
        (_wire(7, b""), ConnectionError("down"), None, None),
        (_wire(7, b""), HttpxLikeError("connect timeout"), None, None),
        (
            _wire(7, b"\xff"),
            SerializationError("x"),
            FakeRegistry(SchemaRegistryError(404, 40403, "nf")),
            "unknown schema id",
        ),
        (_wire(7, b"\xff"), SerializationError("x"), FakeRegistry(references=["r"]), None),
    ],
    ids=[
        "json",
        "short",
        "not-bytes",
        "garbage-body",
        "decodable",
        "sr-404",
        "sr-500",
        "network",
        "httpx",
        "lookup-404",
        "references",
    ],
)
def test_decode_failure_classification(value, error, registry, permanent):
    lst = _decoder(error, registry)
    if permanent is None:
        with pytest.raises(type(error)):
            lst._decode(value)
    else:
        with pytest.raises(PermanentMessageError, match=permanent):
            lst._decode(value)


def test_registry_outage_during_the_check_is_transient():
    lst = _decoder(
        SerializationError("x"), FakeRegistry(SchemaRegistryError(503, 50003, "unavailable"))
    )
    with pytest.raises(SchemaRegistryError):
        lst._decode(_wire(7, b"\xff"))


def test_decoded_value_must_be_a_record():
    lst = TransactionListener(settings(), FakeEngine(), FakeRedis())
    lst._deserializer = lambda value, ctx: ["not", "a", "record"]
    with pytest.raises(PermanentMessageError, match="Avro record"):
        lst._decode(b"\x00\x00\x00\x00\x01")


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-10-17T12:00:00Z", datetime(2026, 10, 17, 12, tzinfo=UTC)),
        ("2026-10-17T15:00:00+03:00", datetime(2026, 10, 17, 12, tzinfo=UTC)),
        ("2026-10-17T12:00:00", datetime(2026, 10, 17, 12, tzinfo=UTC)),  # naive = UTC
        (" 2026-10-17 12:00:00+00:00 ", datetime(2026, 10, 17, 12, tzinfo=UTC)),
        ("yesterday", None),
        ("0001-01-01T00:00:00+01:00", None),  # overflow
        (1760702400, None),
        (None, None),
    ],
)
def test_transaction_date_parsing(raw, expected):
    parsed = parse_transaction_date(raw)
    assert parsed == expected
    if parsed is not None:
        assert parsed.tzinfo is UTC


def test_parse_transaction_strips_and_converts():
    tx = parse_transaction(
        event(transaction_id=" tx-1 ", user_id=f" {USER} ", mcc_code="5411 ", amount="99.90")
    )
    assert (tx.transaction_id, tx.user_id, tx.mcc, tx.amount) == (
        "tx-1",
        USER,
        "5411",
        Decimal("99.90"),
    )


@pytest.mark.parametrize("field_name", mod.REQUIRED_FIELDS)
def test_every_required_field_is_checked(field_name):
    with pytest.raises(PermanentMessageError, match=field_name):
        parse_transaction(event(**{field_name: "  "}))
    with pytest.raises(PermanentMessageError, match=field_name):
        parse_transaction(event(**{field_name: None}))


def test_parse_transaction_requires_a_record():
    with pytest.raises(PermanentMessageError, match="TransactionEvent record"):
        parse_transaction(["not", "a", "record"])


async def test_pause_returns_early_when_stopping():
    import asyncio

    lst = TransactionListener(settings(), FakeEngine(), FakeRedis())
    await lst._pause(0.0)
    lst._stop.set()
    await asyncio.wait_for(lst._pause(30.0), timeout=1.0)
