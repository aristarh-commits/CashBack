"""B43 against real infrastructure: ClickHouse, Kafka (KRaft) and Schema Registry.

Opt-in (excluded from the unit gate by ``-m "not integration"``); point the
ETL_IT_* variables at throw-away containers, e.g. the ones
``tests/integration/stack.sh`` starts (CI does the same)::

    tests/integration/stack.sh up
    env $(tests/integration/stack.sh env) python -m pytest tests/integration -m integration
    tests/integration/stack.sh down

Every test gets its own ClickHouse database (with
``infrastructure/clickhouse/migrations`` applied) and its own Kafka topic /
consumer group, so runs do not interfere with each other.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pandas as pd
import pyarrow.parquet as pq
import pytest
from aiokafka import AIOKafkaConsumer, TopicPartition
from app import (
    airflow_history,
    effect,
    feature_eng,
    personal_data,
    popularity,
    quarantine,
    reconcile,
    refunds,
    rfm_score,
    stages,
)
from app import settings as settings_mod
from app.ch_loader import ClickHouseLoader, SchemaMismatchError
from app.kafka_consumer import ExtractManifest, StagingWriter

from tests.dag_runner import AirflowFailException, load_dag, run

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[4]
MIGRATIONS = REPO / "infrastructure" / "clickhouse" / "migrations"
AVRO_SCHEMA = REPO / "infrastructure" / "kafka" / "schemas" / "transaction_event.avsc"

CH_HOST = os.getenv("ETL_IT_CLICKHOUSE_HOST", "127.0.0.1")
CH_PORT = os.getenv("ETL_IT_CLICKHOUSE_PORT")
CH_USER = os.getenv("ETL_IT_CLICKHOUSE_USER", "cashback")
CH_PASSWORD = os.getenv("ETL_IT_CLICKHOUSE_PASSWORD", "cashback")
KAFKA = os.getenv("ETL_IT_KAFKA_BOOTSTRAP")
SCHEMA_REGISTRY = os.getenv("ETL_IT_SCHEMA_REGISTRY_URL")

POSTGRES = os.getenv("ETL_IT_POSTGRES_DSN")

needs_clickhouse = pytest.mark.skipif(not CH_PORT, reason="ETL_IT_CLICKHOUSE_PORT is not set")
needs_kafka = pytest.mark.skipif(
    not (KAFKA and SCHEMA_REGISTRY),
    reason="ETL_IT_KAFKA_BOOTSTRAP / ETL_IT_SCHEMA_REGISTRY_URL are not set",
)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
CUSTOMERS = [str(uuid.uuid4()) for _ in range(7)]


def consent(client, *user_ids: str) -> None:
    client.insert(
        "consented_users",
        [[uuid.UUID(user_id), 1] for user_id in user_ids],
        column_names=["user_id", "sync_id"],
    )


def _statements(sql: str) -> list[str]:
    body = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))
    return [s.strip() for s in body.split(";") if s.strip()]


def _apply_migration(client, path: Path) -> None:
    for stmt in _statements(path.read_text(encoding="utf-8")):
        client.command(stmt)


@pytest.fixture
def ch():
    import clickhouse_connect

    admin = clickhouse_connect.get_client(
        host=CH_HOST, port=int(CH_PORT), username=CH_USER, password=CH_PASSWORD
    )
    db = f"etl_it_{uuid.uuid4().hex[:10]}"
    admin.command(f"CREATE DATABASE {db}")
    client = clickhouse_connect.get_client(
        host=CH_HOST, port=int(CH_PORT), username=CH_USER, password=CH_PASSWORD, database=db
    )
    try:
        for path in sorted(MIGRATIONS.glob("*.sql")):
            _apply_migration(client, path)
        consent(client, *CUSTOMERS)
        yield client
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {db}")


def _record(i: int, **overrides) -> dict:
    base = {
        "transaction_id": f"tx-{uuid.uuid4()}",
        "user_id": CUSTOMERS[i % len(CUSTOMERS)],
        "mcc_code": "5411",
        "amount": f"{100 + i}.25",
        "currency": "RUB",
        "transaction_date": (datetime.now(UTC) - timedelta(hours=1, minutes=i)).isoformat(),
        "channel": "POS",
        "merchant_id": None if i % 2 else f"MID-{i}",
        "metadata": '{"device": "android"}',
    }
    base.update(overrides)
    return base


def _stage_like_dag(tmp_path: Path, records: list[dict]) -> Path:
    staged = StagingWriter(tmp_path).write_batch(records)
    clean = Path(str(staged).replace(".parquet", ".clean.parquet"))
    pd.DataFrame.from_records(pq.read_table(staged, partitioning=None).to_pylist()).to_parquet(
        clean, index=False
    )
    return clean


def _count(client, table: str = "transactions_raw") -> tuple[int, int]:
    rows, ids = client.query(f"SELECT count(), uniqExact(transaction_id) FROM {table}").result_rows[
        0
    ]
    return rows, ids


# ---------------------------------------------------------------------------
# (a) + (c): projection, flush and idempotent reload on real ClickHouse
# ---------------------------------------------------------------------------
@needs_clickhouse
def test_loader_lands_avro_records_and_reload_does_not_duplicate(ch, tmp_path):
    records = [_record(i) for i in range(50)]
    path = _stage_like_dag(tmp_path / "a", records)
    assert "metadata" in pq.read_table(path, partitioning=None).column_names

    assert ClickHouseLoader(ch).load_paths([path]) == 50
    # No waiting for the Buffer engine's 10-60 s timer: the loader flushed.
    assert _count(ch) == (50, 50)

    first = records[0]
    row = ch.query(
        "SELECT toString(user_id), amount, merchant_id, merchant_name, transaction_date, "
        "is_weekend, inserted_at FROM transactions_raw WHERE transaction_id = %(tid)s",
        parameters={"tid": first["transaction_id"]},
    ).result_rows[0]
    assert row[0] == first["user_id"]
    assert row[1] == Decimal(first["amount"])
    assert row[2] == first["merchant_id"] and row[3] == ""  # DEFAULT for absent columns
    expected_ts = datetime.fromisoformat(first["transaction_date"]).replace(microsecond=0)
    assert row[4].replace(tzinfo=UTC) == expected_ts
    assert row[6] is not None

    # Retried load (new Airflow try) of the same file: nothing new.
    assert ClickHouseLoader(ch).load_paths([path]) == 0
    assert _count(ch) == (50, 50)
    assert _count(ch, "transactions_buffer") == (50, 50)  # buffer + destination

    # Kafka redelivery: 10 already-loaded records + 5 new ones in one file.
    new = [_record(100 + i) for i in range(5)]
    overlap = _stage_like_dag(tmp_path / "b", records[:10] + new)
    assert ClickHouseLoader(ch).load_paths([overlap]) == 5
    assert _count(ch) == (55, 55)


@needs_clickhouse
def test_loader_leaves_out_customers_without_consent(ch, tmp_path):
    known, unknown = [_record(i) for i in range(10)], str(uuid.uuid4())
    known[0]["user_id"] = known[0]["user_id"].upper()  # the same customer for ClickHouse
    strangers = [_record(20 + i, user_id=unknown) for i in range(3)]
    loader = ClickHouseLoader(ch)
    paths = [
        _stage_like_dag(tmp_path / "a", known[:5] + strangers[:2] + known[5:]),
        _stage_like_dag(tmp_path / "b", strangers[2:]),
    ]
    assert loader.load_paths(paths) == 10
    assert (loader.rows_without_consent, loader.quarantined_rows) == (3, 0)
    assert _count(ch) == (10, 10)
    # Consent given later opens the purchases that come later, not these.
    consent(ch, unknown)
    assert ClickHouseLoader(ch).load_paths([_stage_like_dag(tmp_path / "c", strangers[2:])]) == 1


@needs_clickhouse
def test_loader_quarantines_rows_clickhouse_rejects(ch, tmp_path):
    """Rows the server cannot parse are set aside; the rest of the file lands."""
    good = [_record(i) for i in range(20)]
    bad = [
        _record(90, user_id="user-42"),
        _record(91, user_id=f"{{{CUSTOMERS[0]}}}"),
        _record(92, amount="1_000"),
        _record(93, mcc_code="54111"),
    ]
    path = _stage_like_dag(tmp_path, good[:7] + bad[:2] + good[7:15] + bad[2:] + good[15:])

    loader = ClickHouseLoader(ch)
    assert loader.load_paths([path]) == 20
    assert _count(ch) == (20, 20)
    assert loader.quarantined_rows == 4
    entries = [
        json.loads(line) for line in Path(loader.quarantine_files[0]).read_text().splitlines()
    ]
    assert {e["record"]["transaction_id"]: e["code"] for e in entries} == {
        bad[0]["transaction_id"]: 376,
        bad[1]["transaction_id"]: 6,
        bad[2]["transaction_id"]: 6,
        bad[3]["transaction_id"]: 131,
    }
    # A re-run of the load does not duplicate rows and quarantines the same ones.
    again = ClickHouseLoader(ch)
    assert again.load_paths([path]) == 0 and again.quarantined_rows == 4
    assert _count(ch) == (20, 20)


@needs_clickhouse
def test_loader_rejects_file_without_required_column(ch, tmp_path):
    path = _stage_like_dag(tmp_path, [_record(0)])
    table = pq.read_table(path, partitioning=None).drop_columns(["amount"])
    pq.write_table(table, path)
    with pytest.raises(SchemaMismatchError, match="amount"):
        ClickHouseLoader(ch).load_paths([path])
    assert _count(ch) == (0, 0)


# ---------------------------------------------------------------------------
# RFM: признаки ушедших клиентов и users.rfm_score (этап F)
# ---------------------------------------------------------------------------
class _NullRedis:
    def pipeline(self):
        return self

    def set(self, *_a, **_kw) -> None: ...

    def execute(self) -> None: ...


def _features(client) -> dict[str, tuple[int, int, Decimal]]:
    return {row[0]: row[1:] for row in client.query(rfm_score.FEATURES_SQL).result_rows}


@needs_clickhouse
def test_inactive_client_features_go_to_zero_and_the_rest_do_not(ch):
    """Клиент без покупок в окне: строка признаков обновляется нулями, а не
    остаётся навсегда такой, какой была в последний активный день."""
    left, active, never = (str(uuid.uuid4()) for _ in range(3))
    consent(ch, left, active, never)
    old, recent = datetime.now(UTC) - timedelta(days=200), datetime.now(UTC) - timedelta(days=2)
    ch.insert(
        "transactions_raw",
        [
            ["t1", uuid.UUID(left), old, Decimal("500.00"), "5411"],
            ["t2", uuid.UUID(active), old, Decimal("70.00"), "5411"],
            ["t3", uuid.UUID(active), recent, Decimal("30.00"), "5812"],
            ["t4", uuid.UUID(never), old, Decimal("10.00"), "5411"],
        ],
        column_names=["transaction_id", "user_id", "transaction_date", "amount", "mcc_code"],
    )
    for uid in (left, active):  # признаки, посчитанные, когда оба покупали
        ch.command(
            "INSERT INTO user_rfm_features (user_id, computed_at, recency_days, "
            "frequency_total, monetary_total, freq_5411) VALUES "
            f"('{uid}', now() - INTERVAL 150 DAY, 1, 9, 900, 9)"
        )

    computer = feature_eng.RFMComputer(ch, _NullRedis())
    assert computer.run(window_days=90) == 1

    features = _features(ch)
    assert features[left] == (200, 0, Decimal("0"))
    assert features[active] == (2, 1, Decimal("30.00"))
    assert never not in features  # строки признаков не было — и не появилась
    # Повторный запуск даёт то же самое.
    assert computer.run(window_days=90) == 1
    assert _features(ch) == features


@needs_clickhouse
@pytest.mark.skipif(not POSTGRES, reason="ETL_IT_POSTGRES_DSN is not set")
def test_rfm_scores_reach_postgres(ch):
    import psycopg2

    users = [str(uuid.uuid4()) for _ in range(10)]
    ch.insert(
        "user_rfm_features",
        [[uuid.UUID(u), 90 - i * 9, i, Decimal(i * 100)] for i, u in enumerate(users)],
        column_names=["user_id", "recency_days", "frequency_total", "monetary_total"],
    )
    name = f"etl_it_{uuid.uuid4().hex[:10]}"
    admin = psycopg2.connect(POSTGRES)
    admin.autocommit = True
    dsn = urlunsplit(urlsplit(POSTGRES)._replace(path=f"/{name}"))
    unknown = str(uuid.uuid4())
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
        conn = psycopg2.connect(dsn)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "CREATE TABLE users (user_id uuid PRIMARY KEY, rfm_score smallint "
                    "CHECK (rfm_score BETWEEN 1 AND 5))"
                )  # миграции 001 + 009
                cur.execute(
                    "INSERT INTO users SELECT unnest(%s::uuid[]), NULL", ([*users[1:], unknown],)
                )
                cur.execute("UPDATE users SET rfm_score = 4 WHERE user_id = %s", (unknown,))

            service_dsn = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
            assert rfm_score.update_users(ch, service_dsn) == 9
            assert rfm_score.update_users(ch, service_dsn) == 0  # без лишних записей

            with conn, conn.cursor() as cur:
                cur.execute("SELECT user_id::text, rfm_score FROM users")
                stored = dict(cur.fetchall())
        finally:
            conn.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()
    assert [stored[u] for u in users[1:]] == [1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert stored[unknown] == 4  # клиента без признаков не трогает


# ---------------------------------------------------------------------------
# (b) + (d): the DAG's task code against real Kafka / Schema Registry / ClickHouse
# ---------------------------------------------------------------------------
async def _create_topic(topic: str, partitions: int) -> None:
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic

    admin = AIOKafkaAdminClient(bootstrap_servers=KAFKA)
    await admin.start()
    try:
        await admin.create_topics(
            [NewTopic(topic, num_partitions=partitions, replication_factor=1)]
        )
    finally:
        await admin.close()


def _produce(topic: str, records: list[dict], poison: list[tuple[int, bytes]]) -> None:
    from confluent_kafka import Producer
    from confluent_kafka.schema_registry import SchemaRegistryClient
    from confluent_kafka.schema_registry.avro import AvroSerializer
    from confluent_kafka.serialization import MessageField, SerializationContext

    serializer = AvroSerializer(
        SchemaRegistryClient({"url": SCHEMA_REGISTRY}), AVRO_SCHEMA.read_text(encoding="utf-8")
    )
    producer = Producer({"bootstrap.servers": KAFKA})
    ctx = SerializationContext(topic, MessageField.VALUE)
    for i, rec in enumerate(records):
        producer.produce(topic, value=serializer(rec, ctx), partition=i % 2)
    for partition, raw in poison:
        producer.produce(topic, value=raw, partition=partition)
    assert producer.flush(30) == 0


async def _group_offsets(group: str, topic: str) -> tuple[dict, dict]:
    """(committed, end) offsets per partition, read through the broker."""
    consumer = AIOKafkaConsumer(bootstrap_servers=KAFKA, group_id=group, enable_auto_commit=False)
    await consumer.start()
    try:
        tps = [TopicPartition(topic, p) for p in (0, 1)]
        consumer.assign(tps)
        committed = {tp.partition: await consumer.committed(tp) for tp in tps}
        end = {tp.partition: o for tp, o in (await consumer.end_offsets(tps)).items()}
        return committed, end
    finally:
        await consumer.stop()


@needs_clickhouse
@needs_kafka
def test_daily_dag_commits_offsets_only_after_successful_load(ch, tmp_path, monkeypatch):
    topic = f"it.transactions.{uuid.uuid4().hex[:8]}"
    group = f"it-etl-{uuid.uuid4().hex[:8]}"
    asyncio.run(_create_topic(topic, partitions=2))
    records = [_record(i) for i in range(30)]
    _produce(topic, records, poison=[(0, b"\x00\x00\x00\x00\x2anot avro at all")])

    # RFM recomputation is not part of B43 and needs Redis; it runs on a
    # separate branch of the DAG and does not gate the offset commit.
    nodes, stubs = _dag(monkeypatch, ch, tmp_path, topic, group, schema_registry=SCHEMA_REGISTRY)

    # Run 1 — the load fails for real (the buffer table is gone).
    ch.command("DROP TABLE transactions_buffer")
    results, failed = run(nodes, stubs)
    assert isinstance(failed.get("load_to_clickhouse"), SchemaMismatchError)
    assert "commit_kafka_offsets" in failed and failed["commit_kafka_offsets"] is None
    first = ExtractManifest.read(results["extract_transactions"])
    committed, end = asyncio.run(_group_offsets(group, topic))
    assert end == {0: 16, 1: 15}  # 15 + poison on p0, 15 on p1
    assert first.records == 30 and first.offsets == end
    assert first.dead_letter_count == 1 and Path(first.dead_letter_files[0]).exists()
    assert committed == {0: None, 1: None}  # extract staged but did not commit

    # Run 2 — ClickHouse is back: the same messages are re-read and loaded once.
    _apply_migration(ch, MIGRATIONS / "003_create_buffer_table.sql")
    results, failed = run(nodes, stubs)
    # The poison message was dead-lettered (schema id 42 is unknown): the
    # offsets move past it, and the run says so instead of being green.
    assert set(failed) == {"check_quarantine"}
    assert isinstance(failed["check_quarantine"], AirflowFailException)
    second = ExtractManifest.read(results["extract_transactions"])
    assert second.records == 30  # nothing was lost by run 1
    assert second.dead_letter_count == 1
    [dead] = [
        json.loads(line) for line in Path(second.dead_letter_files[0]).read_text().splitlines()
    ]
    assert "unknown schema id" in dead["error"] and "40403" in dead["error"]
    assert results["load_to_clickhouse"]["rows"] == 30
    assert _count(ch) == (30, 30)
    committed, end = asyncio.run(_group_offsets(group, topic))
    assert committed == end == second.offsets
    assert results["commit_kafka_offsets"] == {"0": 16, "1": 15}

    # Re-running the commit task (Airflow retry) is a no-op and never rewinds.
    commit = nodes["commit_kafka_offsets"].fn
    assert commit(results["extract_transactions"], results["load_to_clickhouse"]) == {}
    assert commit(_stale(first, tmp_path), {}) == {}
    assert asyncio.run(_group_offsets(group, topic))[0] == end

    # Run 3 — topic drained: nothing staged, nothing loaded, offsets unchanged.
    results, failed = run(nodes, stubs)
    assert failed == {}
    third = ExtractManifest.read(results["extract_transactions"])
    assert third.records == 0 and third.files == [] and third.offsets == {}
    assert _count(ch) == (30, 30)
    assert asyncio.run(_group_offsets(group, topic))[0] == end


def _stale(manifest: ExtractManifest, tmp_path: Path) -> str:
    """A manifest from an older run (lower offsets) — committing it must not rewind."""
    stale = ExtractManifest(
        topic=manifest.topic, group_id=manifest.group_id, offsets={p: 1 for p in manifest.offsets}
    )
    return str(StagingWriter(tmp_path / "stale").write_manifest(stale))


def _dag(monkeypatch, ch, tmp_path, topic: str, group: str, *, schema_registry: str):
    cfg = settings_mod.Settings(
        kafka_bootstrap_servers=KAFKA,
        schema_registry_url=schema_registry,
        kafka_topic_transactions=topic,
        kafka_consumer_group=group,
        clickhouse_host=CH_HOST,
        clickhouse_http_port=int(CH_PORT),
        clickhouse_user=CH_USER,
        clickhouse_password=CH_PASSWORD,
        clickhouse_db=ch.database,
        staging_dir=str(tmp_path),
    )
    monkeypatch.setattr(settings_mod, "get_settings", lambda: cfg)
    monkeypatch.setattr(personal_data, "update", lambda ch, dsn: {"customers": len(CUSTOMERS)})
    monkeypatch.setattr(refunds, "load_refunds", lambda ch, dsn: 0)
    monkeypatch.setattr(feature_eng.RFMComputer, "run", lambda self, window_days: 0)
    monkeypatch.setattr(rfm_score, "update_users", lambda ch, dsn: 0)
    monkeypatch.setattr(popularity, "update", lambda ch, dsn, *, window_days: 0)
    monkeypatch.setattr(effect, "measure", lambda ch, dsn: 0)
    monkeypatch.setattr(reconcile, "find_unpaid_purchases", lambda ch, dsn, **_kw: {})
    monkeypatch.setattr(
        quarantine,
        "report",
        lambda staging, dsn: quarantine.count_by_kind(quarantine.open_files(staging)),
    )
    monkeypatch.setattr(stages, "succeeded", lambda stage, dsn: None)
    monkeypatch.setattr(airflow_history, "clean", lambda *, keep: {})  # needs Airflow itself
    return load_dag(monkeypatch), {"check_kafka_lag": {"lag_per_partition": {}, "topic": topic}}


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@needs_clickhouse
@needs_kafka
def test_registry_outage_fails_extract_and_commits_nothing(ch, tmp_path, monkeypatch):
    """B43 review: an unreachable Schema Registry dead-lettered every message
    and the offsets were committed past them — silent loss of valid data."""
    topic = f"it.transactions.{uuid.uuid4().hex[:8]}"
    group = f"it-etl-{uuid.uuid4().hex[:8]}"
    asyncio.run(_create_topic(topic, partitions=2))
    records = [_record(i) for i in range(8)]
    _produce(topic, records, poison=[])

    down = f"http://127.0.0.1:{_closed_port()}"  # the real client, connection refused
    nodes, stubs = _dag(monkeypatch, ch, tmp_path / "down", topic, group, schema_registry=down)
    _results, failed = run(nodes, stubs)
    assert set(failed) >= {"extract_transactions", "commit_kafka_offsets"}
    assert list((tmp_path / "down").rglob("dead_letter_*")) == []
    assert asyncio.run(_group_offsets(group, topic))[0] == {0: None, 1: None}
    assert _count(ch) == (0, 0)

    # Registry reachable again: everything is read again and lands.
    nodes, stubs = _dag(
        monkeypatch, ch, tmp_path / "up", topic, group, schema_registry=SCHEMA_REGISTRY
    )
    results, failed = run(nodes, stubs)
    assert failed == {}
    assert results["load_to_clickhouse"]["rows"] == 8 and _count(ch) == (8, 8)
    committed, end = asyncio.run(_group_offsets(group, topic))
    assert committed == end == {0: 4, 1: 4}


@needs_clickhouse
@needs_kafka
def test_poison_rows_do_not_block_the_pipeline(ch, tmp_path, monkeypatch):
    """B43 review: rows the validator passed but ClickHouse rejected (or that
    crashed the validator) failed every run, so the offsets never advanced."""
    topic = f"it.transactions.{uuid.uuid4().hex[:8]}"
    group = f"it-etl-{uuid.uuid4().hex[:8]}"
    asyncio.run(_create_topic(topic, partitions=2))
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)
    shapes = [
        hour_ago.isoformat(),
        hour_ago.isoformat().replace("+00:00", "Z"),
        hour_ago.replace(microsecond=123456).isoformat(),
        hour_ago.replace(tzinfo=None).isoformat(),
    ]
    good = [_record(i, transaction_date=shapes[i % len(shapes)]) for i in range(10)]
    bad = [_record(20, user_id="user-42"), _record(21, amount="1_000"), _record(22, amount="NaN")]
    _produce(topic, good + bad, poison=[])
    nodes, stubs = _dag(monkeypatch, ch, tmp_path, topic, group, schema_registry=SCHEMA_REGISTRY)

    results, failed = run(nodes, stubs)

    assert failed == {}
    assert results["load_to_clickhouse"] == {
        "rows": 10,
        "without_consent": 0,
        "quarantined_rows": 0,
        "quarantine_files": [],
    }
    assert _count(ch) == (10, 10)
    loaded = dict(
        ch.query("SELECT transaction_id, transaction_date FROM transactions_raw").result_rows
    )
    assert {loaded[r["transaction_id"]].replace(tzinfo=UTC) for r in good} == {hour_ago}
    committed, end = asyncio.run(_group_offsets(group, topic))
    assert committed == end == {0: 7, 1: 6}
    [rejected] = tmp_path.rglob("rejected_*.jsonl")
    entries = {
        json.loads(line)["record"]["transaction_id"]: json.loads(line)
        for line in rejected.read_text().splitlines()
    }
    assert {tid: e["rule"] for tid, e in entries.items()} == {
        bad[0]["transaction_id"]: "R1_not_null",
        bad[1]["transaction_id"]: "R2_amount_range",
        bad[2]["transaction_id"]: "R2_amount_range",
    }
