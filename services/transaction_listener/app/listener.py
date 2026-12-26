"""TransactionListener — chapter 3.2, listing 3.11 (stage C: B45).

Consumes Avro-serialised TransactionEvent records from
``transactions.raw`` (group ``cashback-accrual-group`` — *separate*
from the ETL group), and triggers an accrual when the user has an
active accepted offer for the same MCC. RefundEvent records from
``transactions.refunds`` take the cashback of returned purchases back
(``AccrualEngine.refund``); the two topics are not ordered relative to each
other, so a refund may come before its purchase. Everything below about delivery
holds for both.

The hot-path check is O(1) — we look up Redis ``accepted_offers:{user_id}:{mcc_code}``
and short-circuit when no key is present. Postgres (``AccrualEngine``) is
the authority: the offer is consumed in the accrual transaction.

A purchase processed late (consumer lag, a long outage) is judged as of the
moment it was made. Its offer's key may be gone, or replaced by the next
offer, so the offer that covered the purchase is looked up in Postgres:

* no key, and the purchase is at least ``late_purchase_after_s`` old. A
  younger one keeps the O(1) path: mobile_api holds the key for a while after
  the offer expires, so within that time "no key" means "no offer";
* the key holds an offer accepted after the purchase.

Delivery semantics — at-least-once; the engine is idempotent, so a replay
ends in ``duplicate``:

* an offset is committed only past messages that are done: accrued,
  skipped by a business rule, or dead-lettered;
* an *outage* — Postgres / Redis / Kafka / Schema Registry unreachable,
  timeouts, deadlocks, serialisation failures, a schema not migrated yet — is
  NOT committed: the failed partition is sought back to the failed offset
  (every other partition with unprocessed records of the batch to its first
  one), offsets before it are committed, and the batch is re-read after a
  pause of 1 s doubling up to 30 s, for as long as the outage lasts;
* an *unexpected* failure — neither an outage nor provably about the message,
  e.g. a bug that one purchase runs into — is retried with the same backoff,
  but only its partition is paused, and only for ``unexpected_error_attempts``
  attempts. Then the message is dead-lettered like a permanent failure: the
  purchases behind it are paid, ``app.dlq`` replays it once the bug is fixed;
* a *permanent* failure — undecodable Avro, missing or invalid fields, a
  purchase dated in the future (beyond ``future_purchase_tolerance_s``), a
  data error from Postgres (SQLSTATE class 22/23) — publishes the raw
  message to the DLQ topic ``transactions.accrual.dlq`` (created on demand;
  the error and the source coordinates in headers) and is then committed
  past. A failed DLQ publish is retryable;
* ``auto_offset_reset='earliest'``: a new group starts at the beginning of
  the topic, so transactions published before its first commit are not
  skipped;
* a failed commit (e.g. during a rebalance) is logged and the loop goes on:
  the next commit supersedes it, a new owner re-reads from the last one.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

import fastavro
import structlog
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import KafkaError
from confluent_kafka.schema_registry import SchemaRegistryClient
from confluent_kafka.schema_registry.avro import AvroDeserializer
from confluent_kafka.schema_registry.error import SchemaRegistryError
from confluent_kafka.serialization import MessageField, SerializationContext
from prometheus_client import Counter
from redis.exceptions import RedisError
from redis.exceptions import ResponseError as RedisResponseError
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

log = structlog.get_logger("listener")


PROCESSED = Counter(
    "transaction_listener_processed_total",
    "Transactions consumed from Kafka",
    ["outcome"],
)
# The alert is an increase of this series: without the 0 the first dead letter
# after a start would be its first sample, i.e. no increase.
PROCESSED.labels(outcome="dead_lettered")
RETRIES = Counter(
    "transaction_listener_retries_total",
    "Messages re-read after an outage or an unexpected failure (offset not committed)",
)
OFFER_LOOKUPS = Counter(
    "transaction_listener_offer_lookups_total",
    "Purchases whose offer was looked up in Postgres instead of Redis",
    ["result"],
)
COMMIT_FAILURES = Counter(
    "transaction_listener_commit_failures_total",
    "Offset commits that failed (e.g. during a rebalance)",
)

# Confluent Schema Registry wire format: magic byte 0, 4-byte big-endian schema id.
_MAGIC_BYTE = 0
_HEADER_SIZE = 5
# Schema Registry "Schema not found" (GET /schemas/ids/{id} -> 404).
_SR_SCHEMA_NOT_FOUND = 40403
# HTTP stacks of the Schema Registry client (requests in older, httpx in
# newer confluent-kafka releases).
_TRANSPORT_MODULES = frozenset({"requests", "urllib3", "httpx", "httpcore", "httpx2", "httpcore2"})
# Postgres errors about the data of THIS message: data exception (22…),
# integrity constraint violation (23…). Every other SQLSTATE is retried.
_PERMANENT_SQLSTATE_CLASSES = frozenset({"22", "23"})
# … and about the database, not the message: connection (08), a plan cached
# before a migration (0A), transaction state and read-only standby (25, 26),
# auth (28), no such database / schema (3D, 3F), rollback / deadlock (40),
# undefined object during a deploy (42), resources (53), locks (55), shutdown
# (57), I/O (58), internal (XX). The rest, e.g. P0 (RAISE), is unexpected.
_OUTAGE_SQLSTATE_CLASSES = frozenset(
    {"08", "0A", "25", "26", "28", "3D", "3F", "40", "42", "53", "55", "57", "58", "XX"}
)
_OUTAGE_ERRORS = (OSError, RedisError, KafkaError, SchemaRegistryError, PoolTimeoutError)
_KAFKA_TOPIC_ALREADY_EXISTS = 36
# The DLQ holds the only copy of a purchase that is committed past: it waits
# for ``app.dlq`` however long that takes, not for the broker's default 7 days.
_DLQ_TOPIC_CONFIG = {"retention.ms": "-1"}

REQUIRED_FIELDS = ("transaction_id", "user_id", "mcc_code", "amount", "transaction_date")
REFUND_FIELDS = ("refund_id", "transaction_id", "user_id", "amount", "refund_date")


class PermanentMessageError(ValueError):
    """The message can never be processed; it goes to the DLQ."""


@dataclass
class _Stuck:
    """A partition whose next message fails unexpectedly."""

    offset: int
    attempts: int
    resume_at: Optional[float] = None  # loop time; None — not paused


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and what it wraps (SQLAlchemy keeps the driver's error in ``orig``)."""
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = getattr(cur, "orig", None) or cur.__cause__


def _sqlstate(exc: BaseException) -> Optional[str]:
    """SQLSTATE of a (SQLAlchemy-wrapped) asyncpg error, if any."""
    for cur in _causes(exc):
        state = getattr(cur, "sqlstate", None)
        if isinstance(state, str) and state:
            return state
    return None


def is_retryable(exc: BaseException) -> bool:
    """``False`` only when the failure is provably about the message itself.

    Anything else is retried, and for how long depends on ``is_outage``.
    """
    if isinstance(exc, PermanentMessageError):
        return False
    state = _sqlstate(exc)
    if state is not None:
        return state[:2] not in _PERMANENT_SQLSTATE_CLASSES
    if isinstance(exc, RedisResponseError) and str(exc).startswith("WRONGTYPE"):
        return False  # the offer key holds a non-string: no retry fixes it
    return True


def is_outage(exc: BaseException) -> bool:
    """A dependency is down or being deployed: any purchase would fail now, so
    it is retried for as long as it takes and never dead-lettered.

    ``False`` for a retryable error — an unexpected one: with everything up,
    this purchase does not go through.
    """
    if not is_retryable(exc):
        return False
    state = _sqlstate(exc)
    if state is not None:
        return state[:2] in _OUTAGE_SQLSTATE_CLASSES
    # A DBAPIError without a SQLSTATE comes from the driver: the connection is
    # gone. (An argument the driver refuses does have one, 22000.)
    return isinstance(exc, DBAPIError) or any(
        isinstance(cur, _OUTAGE_ERRORS) or _is_transport_error(cur) for cur in _causes(exc)
    )


def _is_transport_error(exc: BaseException) -> bool:
    """Network-level failure talking to the Schema Registry (always transient)."""
    if isinstance(exc, OSError):
        return True
    return type(exc).__module__.partition(".")[0] in _TRANSPORT_MODULES


def _schema_not_found(exc: SchemaRegistryError) -> Optional[str]:
    if exc.http_status_code == 404 and exc.error_code == _SR_SCHEMA_NOT_FOUND:
        return f"unknown schema id: {exc}"
    return None  # 5xx, auth, a URL that is not a Schema Registry …


def parse_transaction_date(raw: Any) -> Optional[datetime]:
    """ISO-8601 string → aware UTC datetime (naive = UTC); ``None`` if unparsable."""
    if not isinstance(raw, str):
        return None
    try:
        ts = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    try:
        return ts.astimezone(UTC)
    except OverflowError:
        return None


@dataclass(frozen=True)
class Transaction:
    transaction_id: str
    user_id: str
    mcc: str
    amount: Decimal
    transaction_at: datetime


@dataclass(frozen=True)
class Decision:
    """What became of a purchase and which offer it was about."""

    outcome: str
    campaign_id: Optional[str] = None
    recommendation_id: Optional[str] = None
    causes: tuple[str, ...] = ()


# Nothing to explain: paid (now or before), or there was no offer to pay for —
# as with nearly every purchase of the bank.
_NOT_REFUSED = frozenset({"accrued", "duplicate", "no_offer"})


@dataclass(frozen=True)
class Refund:
    refund_id: str
    transaction_id: str
    user_id: str
    amount: Decimal
    refunded_at: datetime


def _parse(evt: Any, record: str, fields: tuple[str, ...], date: str) -> tuple[Decimal, datetime]:
    """Checks what both events have in common → their amount and time."""
    if not isinstance(evt, dict):
        raise PermanentMessageError(f"expected a {record} record, got {type(evt).__name__}")
    missing = [f for f in fields if not isinstance(evt.get(f), str) or not evt[f].strip()]
    if missing:
        raise PermanentMessageError(f"missing or empty fields: {', '.join(missing)}")
    try:
        amount = Decimal(evt["amount"].strip())
    except InvalidOperation:
        raise PermanentMessageError(f"amount is not a number: {evt['amount']!r}") from None
    if not amount.is_finite():
        raise PermanentMessageError(f"amount is not finite: {evt['amount']!r}")
    at = parse_transaction_date(evt[date])
    if at is None:
        raise PermanentMessageError(f"{date} is not ISO-8601: {evt[date]!r}")
    return amount, at


def parse_refund(evt: Any) -> Refund:
    """A decoded RefundEvent → :class:`Refund`, or PermanentMessageError."""
    amount, refunded_at = _parse(evt, "RefundEvent", REFUND_FIELDS, "refund_date")
    if amount <= 0:
        raise PermanentMessageError(f"amount of a refund is not positive: {evt['amount']!r}")
    user_id = evt["user_id"].strip()
    if not _is_uuid(user_id):
        raise PermanentMessageError(f"user_id is not a UUID: {user_id!r}")
    return Refund(
        refund_id=evt["refund_id"].strip(),
        transaction_id=evt["transaction_id"].strip(),
        user_id=user_id,
        amount=amount,
        refunded_at=refunded_at,
    )


def parse_transaction(evt: Any) -> Transaction:
    """A decoded TransactionEvent → :class:`Transaction`, or PermanentMessageError."""
    amount, transaction_at = _parse(evt, "TransactionEvent", REQUIRED_FIELDS, "transaction_date")
    return Transaction(
        transaction_id=evt["transaction_id"].strip(),
        user_id=evt["user_id"].strip(),
        mcc=evt["mcc_code"].strip(),
        amount=amount,
        transaction_at=transaction_at,
    )


def _is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


class TransactionListener:
    BATCH_SIZE: int = 500
    POLL_TIMEOUT_MS: int = 100

    def __init__(
        self,
        settings: Any,
        accrual_engine: Any,
        redis_client: Any,
        *,
        dlq_producer: Any = None,
    ) -> None:
        self._settings = settings
        self._accrual = accrual_engine
        self._redis = redis_client
        # None — до start() и после остановки; методы ниже работают между ними.
        self._consumer: Any = None  # AIOKafkaConsumer
        self._registry: Any = None  # SchemaRegistryClient
        self._deserializer: Any = None  # AvroDeserializer
        # The DLQ producer is injected (tests) or created, acks=all, on the
        # first dead letter and closed with the consumer.
        self._dlq_producer = dlq_producer
        self._owns_dlq_producer = dlq_producer is None
        self._dlq_topic_ready = False
        self._refunds_topic_ready = False
        self._retry_delay = settings.retry_backoff_initial_s
        # In memory: after a restart or a rebalance the attempts start over.
        self._stuck: dict[TopicPartition, _Stuck] = {}
        self._stop = asyncio.Event()

    # ------------------------------------------------------------------
    def connect_registry(self) -> None:
        self._registry = SchemaRegistryClient(self._settings.registry_options())
        self._deserializer = AvroDeserializer(self._registry)

    async def start(self) -> None:
        self.connect_registry()
        if not self._refunds_topic_ready:
            # Subscribing to a topic that does not exist yet would find it only
            # at the next metadata refresh.
            self._refunds_topic_ready = await self._ensure_topic(self._settings.refunds_topic)
        self._consumer = AIOKafkaConsumer(
            self._settings.transactions_topic,
            self._settings.refunds_topic,
            **self._settings.kafka_options(),
            group_id=self._settings.consumer_group_accrual,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
            max_poll_records=self.BATCH_SIZE,
        )
        await self._consumer.start()
        log.info(
            "listener_started",
            topics=[self._settings.transactions_topic, self._settings.refunds_topic],
            group=self._settings.consumer_group_accrual,
        )

    async def stop(self) -> None:
        """Shutdown: the loop does not restart."""
        self._stop.set()
        await self._close()

    async def _close(self) -> None:
        consumer, self._consumer = self._consumer, None
        if consumer is not None:
            with contextlib.suppress(Exception):
                await consumer.stop()
        if self._owns_dlq_producer and self._dlq_producer is not None:
            producer, self._dlq_producer = self._dlq_producer, None
            with contextlib.suppress(Exception):
                await producer.stop()

    # ------------------------------------------------------------------
    def _decode(self, value: Any) -> dict:
        """Avro value → dict. PermanentMessageError if it can never be decoded;
        any other exception (Schema Registry down, 5xx …) is transient.

        Runs in a worker thread: the deserializer talks HTTP to the registry.
        """
        ctx = SerializationContext(self._settings.transactions_topic, MessageField.VALUE)
        try:
            evt = self._deserializer(value, ctx)
        except Exception as exc:
            reason = self._permanent_decode_failure(value, exc)
            if reason is None:
                raise
            raise PermanentMessageError(reason) from exc
        if not isinstance(evt, dict):
            raise PermanentMessageError(f"expected an Avro record, got {type(evt).__name__}")
        return evt

    def _permanent_decode_failure(self, value: Any, exc: Exception) -> Optional[str]:
        """Why ``value`` can never be decoded, or ``None`` if ``exc`` may be transient.

        Same rules as the ETL consumer (services/etl/app/kafka_consumer.py):
        error types alone do not tell these apart, so a failure that is neither
        a registry answer nor a network error is checked by decoding the bytes
        with their registered writer schema.
        """
        if isinstance(exc, SchemaRegistryError):
            return _schema_not_found(exc)
        if _is_transport_error(exc):
            return None
        if not isinstance(value, bytes | bytearray):
            return f"value is not bytes: {type(value).__name__}"
        if len(value) <= _HEADER_SIZE or value[0] != _MAGIC_BYTE:
            return (
                f"not in Schema Registry wire format (magic byte {_MAGIC_BYTE} + "
                f"4-byte schema id): {type(exc).__name__}: {exc}"
            )
        schema_id = int.from_bytes(value[1:_HEADER_SIZE], "big")
        try:
            schema = self._registry.get_schema(schema_id)
        except SchemaRegistryError as sr_exc:
            reason = _schema_not_found(sr_exc)
            if reason is None:
                raise
            return reason
        if getattr(schema, "references", None):
            return None  # named references: cannot decode without the deserializer
        writer = fastavro.parse_schema(json.loads(schema.schema_str))
        try:
            fastavro.schemaless_reader(io.BytesIO(bytes(value[_HEADER_SIZE:])), writer)
        except Exception as decode_exc:  # noqa: BLE001 — local decode of the bytes only
            return (
                f"Avro payload does not decode with schema id {schema_id}: "
                f"{type(decode_exc).__name__}: {decode_exc}"
            )
        return None  # the payload is fine: the deserializer failed for another reason

    async def decode(self, value: Any) -> dict:
        return await asyncio.to_thread(self._decode, value)

    async def process(self, topic: str, value: Any) -> str:
        """Handle one message value → outcome label; raises on failure."""
        if topic == self._settings.refunds_topic:
            return await self._process_refund(value)
        return await self._process_purchase(value)

    async def _process_refund(self, value: Any) -> str:
        refund = parse_refund(await self.decode(value))
        outcome = await self._accrual.refund(
            refund_id=refund.refund_id,
            transaction_id=refund.transaction_id,
            user_id=refund.user_id,
            amount=refund.amount,
            refunded_at=refund.refunded_at,
        )
        if outcome == "refund_mismatch":
            raise PermanentMessageError(
                f"purchase {refund.transaction_id!r} belongs to another customer"
            )
        return outcome

    async def _process_purchase(self, value: Any) -> str:
        tx = parse_transaction(await self.decode(value))
        ahead_s = (tx.transaction_at - datetime.now(UTC)).total_seconds()
        if ahead_s > self._settings.future_purchase_tolerance_s:
            # Its month decides when the cashback is paid out, and its time
            # which offer covers it: neither can be trusted.
            raise PermanentMessageError(
                f"transaction_date is in the future: {tx.transaction_at.isoformat()}"
                " (can be replayed after that time)"
            )
        decision = await self._decide(tx)
        if decision.outcome not in _NOT_REFUSED and _is_uuid(tx.user_id):
            await self._accrual.record_refusal(
                transaction_id=tx.transaction_id,
                user_id=tx.user_id,
                campaign_id=decision.campaign_id,
                recommendation_id=decision.recommendation_id,
                mcc=tx.mcc,
                amount=tx.amount,
                transaction_at=tx.transaction_at,
                reason=decision.outcome,
                causes=list(decision.causes),
            )
        return decision.outcome

    async def _decide(self, tx: Transaction) -> Decision:
        # ---- O(1) Redis check -----------------------------------------
        key = self._settings.accepted_offer_key_fmt.format(
            user_id=tx.user_id,
            mcc_code=tx.mcc,
        )
        offer_payload = await self._redis.get(key)
        if not offer_payload:
            age_s = (datetime.now(UTC) - tx.transaction_at).total_seconds()
            if age_s < self._settings.late_purchase_after_s or not _is_uuid(tx.user_id):
                return Decision("no_offer")
            return await self._accrue_by_past_offer(tx) or Decision("no_offer")

        try:
            offer = json.loads(offer_payload)
        except (TypeError, ValueError):
            offer = None
        if not isinstance(offer, dict):
            log.warning("offer_payload_corrupt", key=key)
            return Decision("bad_offer")
        recommendation_id = offer.get("recommendation_id")
        if not recommendation_id:
            # Written before stage C: no offer row to consume — never paid.
            log.warning("legacy_offer_ignored", key=key)
            return Decision("legacy_offer")
        if not (_is_uuid(recommendation_id) and _is_uuid(offer.get("campaign_id"))):
            log.warning("offer_payload_corrupt", key=key)
            return Decision("bad_offer")
        if not _is_uuid(tx.user_id):
            raise PermanentMessageError(f"user_id is not a UUID: {tx.user_id!r}")

        decision = await self._accrue(tx, str(recommendation_id), str(offer["campaign_id"]))
        if decision.outcome == "accepted_after_purchase":
            return await self._accrue_by_past_offer(tx) or decision
        return decision

    async def _accrue(self, tx: Transaction, recommendation_id: str, campaign_id: str) -> Decision:
        result = await self._accrual.accrue(
            user_id=tx.user_id,
            campaign_id=campaign_id,
            recommendation_id=recommendation_id,
            transaction_id=tx.transaction_id,
            mcc=tx.mcc,
            amount=tx.amount,
            transaction_at=tx.transaction_at,
        )
        return Decision(
            "accrued" if result.accrued else str(result.skipped_reason),
            campaign_id,
            recommendation_id,
            tuple(result.metadata.get("causes", ())),
        )

    async def _accrue_by_past_offer(self, tx: Transaction) -> Optional[Decision]:
        """Decision under the offer that covered the purchase; ``None`` — there
        was none."""
        found = await self._accrual.find_offer(
            user_id=tx.user_id, mcc=tx.mcc, transaction_at=tx.transaction_at
        )
        OFFER_LOOKUPS.labels(result="found" if found else "not_found").inc()
        if found is None:
            return None
        recommendation_id, campaign_id = found
        decision = await self._accrue(tx, recommendation_id, campaign_id)
        log.info(
            "late_purchase",
            transaction_id=tx.transaction_id,
            recommendation_id=recommendation_id,
            transaction_at=tx.transaction_at.isoformat(),
            outcome=decision.outcome,
        )
        return decision

    async def _handle(self, msg: Any) -> str:
        """Outcome of ``msg``; a permanent failure and one unexpected too many
        are dead-lettered. Raises when the message must be retried (incl. a
        failed DLQ publish)."""
        try:
            return await self.process(msg.topic, msg.value)
        except Exception as exc:
            if is_outage(exc):
                raise
            attempts = None
            if is_retryable(exc):
                attempts = self._count_attempt(msg)
                if attempts < self._settings.unexpected_error_attempts:
                    raise
            await self._dead_letter(msg, exc, attempts)
            return "dead_lettered"

    def _count_attempt(self, msg: Any) -> int:
        """Unexpected failures of ``msg`` so far, outages between them aside."""
        tp = TopicPartition(msg.topic, msg.partition)
        stuck = self._stuck.get(tp)
        if stuck is None or stuck.offset != msg.offset:
            stuck = self._stuck[tp] = _Stuck(msg.offset, 0)
        stuck.attempts += 1
        return stuck.attempts

    def _hold(self, tp: TopicPartition, offset: int) -> float:
        """Pause ``tp`` until its next attempt; the pause in seconds."""
        # No entry yet: a permanent failure whose DLQ publish failed unexpectedly.
        stuck = self._stuck.setdefault(tp, _Stuck(offset, 1))
        delay = min(
            self._settings.retry_backoff_initial_s * 2 ** (stuck.attempts - 1),
            self._settings.retry_backoff_max_s,
        )
        with contextlib.suppress(Exception):  # partition revoked meanwhile
            self._consumer.pause(tp)
        stuck.resume_at = asyncio.get_running_loop().time() + delay
        return delay

    def _resume_due(self) -> None:
        now = asyncio.get_running_loop().time()
        for tp, stuck in self._stuck.items():
            if stuck.resume_at is not None and stuck.resume_at <= now:
                stuck.resume_at = None
                with contextlib.suppress(Exception):
                    self._consumer.resume(tp)

    # ------------------------------------------------------------------
    async def _dlq(self) -> Any:
        if self._dlq_producer is None:
            producer = AIOKafkaProducer(
                **self._settings.kafka_options(),
                acks="all",
            )
            await producer.start()
            self._dlq_producer = producer
        if not self._dlq_topic_ready:
            # If that fails the publish still tries (the broker may auto-create
            # the topic) and its failure is retried.
            self._dlq_topic_ready = await self._ensure_topic(
                self._settings.dlq_topic, _DLQ_TOPIC_CONFIG
            )
        return self._dlq_producer

    async def _ensure_topic(self, topic: str, config: Optional[dict[str, str]] = None) -> bool:
        """Create ``topic`` unless it exists; ``False`` if that is not certain."""
        admin = AIOKafkaAdminClient(**self._settings.kafka_options())
        try:
            await admin.start()
            response = await admin.create_topics(
                [
                    NewTopic(
                        topic,
                        num_partitions=1,
                        replication_factor=self._settings.dlq_replication_factor,
                        topic_configs=config,
                    )
                ]
            )
            for name, code, *_ in getattr(response, "topic_errors", ()):
                if name == topic and code not in (0, _KAFKA_TOPIC_ALREADY_EXISTS):
                    log.warning("topic_create_failed", topic=topic, error_code=code)
                    return False
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("topic_create_failed", topic=topic, error=str(exc))
            return False
        finally:
            with contextlib.suppress(Exception):
                await admin.close()

    async def _dead_letter(self, msg: Any, exc: BaseException, attempts: Optional[int]) -> None:
        """Raw message + error to the DLQ, acknowledged before it is committed.

        ``attempts`` — how many times an unexpected failure was tried; its
        traceback is logged, it is the only trace of the bug."""
        error = f"{type(exc).__name__}: {exc}"
        if attempts is not None:
            error += f" (unexpected, gave up after {attempts} attempts)"
        headers = [
            *(getattr(msg, "headers", None) or ()),
            ("dlq.error", error.encode("utf-8")),
            ("dlq.source.topic", str(msg.topic).encode("utf-8")),
            ("dlq.source.partition", str(msg.partition).encode("utf-8")),
            ("dlq.source.offset", str(msg.offset).encode("utf-8")),
            ("dlq.consumer.group", self._settings.consumer_group_accrual.encode("utf-8")),
        ]
        producer = await self._dlq()
        await producer.send_and_wait(
            self._settings.dlq_topic, value=msg.value, key=msg.key, headers=headers
        )
        log.error(
            "dead_lettered",
            topic=msg.topic,
            partition=msg.partition,
            offset=msg.offset,
            dlq=self._settings.dlq_topic,
            error=error,
            exc_info=exc if attempts is not None else None,
        )

    # ------------------------------------------------------------------
    async def _commit(self, offsets: dict[TopicPartition, int]) -> None:
        if not offsets:
            return
        try:
            await self._consumer.commit(offsets)
        except Exception as exc:  # noqa: BLE001 — CommitFailedError on rebalance …
            # Not fatal: the next commit supersedes this one; a new owner of
            # the partition re-reads from the last commit (replays → duplicate).
            COMMIT_FAILURES.inc()
            log.warning(
                "commit_failed",
                error=f"{type(exc).__name__}: {exc}",
                offsets={f"{tp.topic}[{tp.partition}]": o for tp, o in offsets.items()},
            )

    def _rewind(self, tp: TopicPartition, offset: int) -> None:
        try:
            self._consumer.seek(tp, offset)
        except Exception as exc:  # noqa: BLE001 — partition revoked meanwhile
            log.warning(
                "seek_failed", topic=tp.topic, partition=tp.partition, offset=offset, error=str(exc)
            )

    async def _process_batch(self, batch: dict[TopicPartition, list[Any]]) -> bool:
        """Process a polled batch; ``False`` if it stopped on an outage."""
        done: dict[TopicPartition, int] = {}
        items = list(batch.items())
        for index, (tp, msgs) in enumerate(items):
            for msg in msgs:
                try:
                    outcome = await self._handle(msg)
                except Exception as exc:  # noqa: BLE001 — retryable by _handle
                    RETRIES.inc()
                    outage = is_outage(exc)
                    # The consumer's position is already past the whole batch:
                    # without a seek the unprocessed records would be skipped.
                    self._rewind(tp, msg.offset)
                    log.warning(
                        "accrual_retry",
                        topic=tp.topic,
                        partition=tp.partition,
                        offset=msg.offset,
                        outage=outage,
                        retry_in=self._retry_delay if outage else self._hold(tp, msg.offset),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    if not outage:
                        break  # the other partitions go on
                    for later_tp, later_msgs in items[index + 1 :]:
                        self._rewind(later_tp, later_msgs[0].offset)
                    await self._commit(done)
                    return False
                PROCESSED.labels(outcome=outcome).inc()
                done[tp] = msg.offset + 1
                self._stuck.pop(tp, None)
        await self._commit(done)
        return True

    async def _pause(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)

    # ------------------------------------------------------------------
    async def run(self) -> None:
        await self.start()
        try:
            while not self._stop.is_set():
                self._resume_due()
                batch = await self._consumer.getmany(
                    timeout_ms=self.POLL_TIMEOUT_MS,
                    max_records=self.BATCH_SIZE,
                )
                if not batch:
                    continue
                if await self._process_batch(batch):
                    self._retry_delay = self._settings.retry_backoff_initial_s
                else:
                    await self._pause(self._retry_delay)
                    self._retry_delay = min(
                        self._retry_delay * 2, self._settings.retry_backoff_max_s
                    )
        finally:
            await self._close()
