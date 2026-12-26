"""Карантин ETL на настоящих ClickHouse и Schema Registry: команда целиком,
с настройками из окружения, как её запускают в контейнере Airflow.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import structlog
from app import quarantine
from app.ch_loader import ClickHouseLoader

from tests.integration.test_real_pipeline import (
    AVRO_SCHEMA,
    CH_HOST,
    CH_PASSWORD,
    CH_PORT,
    CH_USER,
    SCHEMA_REGISTRY,
    _count,
    _record,
    _stage_like_dag,
    ch,  # noqa: F401
    needs_clickhouse,
    needs_kafka,
)

pytestmark = [pytest.mark.integration, needs_clickhouse]
BY = ("--by", "ivanov")


@pytest.fixture
def staging(ch, tmp_path, monkeypatch):  # noqa: F811
    for name, value in {
        "CLICKHOUSE_HOST": CH_HOST,
        "CLICKHOUSE_HTTP_PORT": CH_PORT,
        "CLICKHOUSE_USER": CH_USER,
        "CLICKHOUSE_PASSWORD": CH_PASSWORD,
        "CLICKHOUSE_DB": ch.database,
        "SCHEMA_REGISTRY_URL": SCHEMA_REGISTRY or "http://127.0.0.1:1",
        "STAGING_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(name, value)
    day = tmp_path / "dt=2026-12-20"
    day.mkdir()
    yield day
    structlog.reset_defaults()  # main() направляет журнал в stderr


def _amounts(client) -> dict[str, str]:
    rows = client.query("SELECT transaction_id, toString(amount) FROM transactions_raw")
    return dict(rows.result_rows)


def test_rows_clickhouse_refused_are_loaded_once_the_data_is_fixed(ch, staging):  # noqa: F811
    """Файл пишет сам загрузчик — replay обязан прочитать именно его формат."""
    good, bad = _record(0), _record(1, mcc_code="54111")
    parquet = _stage_like_dag(staging.parent, [good, bad])
    loader = ClickHouseLoader(ch)
    assert loader.load_paths([parquet]) == 1
    [file] = quarantine.files(staging.parent)
    assert str(file) == loader.quarantine_files[0]

    assert quarantine.main(["replay", "--all", *BY]) == 1  # запись всё ещё испорчена
    [entry] = quarantine.read(file)
    assert entry["rule"] == "R3_mcc_iso18245" and _count(ch) == (1, 1)

    entry["record"]["mcc_code"] = "5411"
    file.write_text(json.dumps(entry, ensure_ascii=False) + "\n", encoding="utf-8")
    assert quarantine.main(["replay", "--all", *BY]) == 0
    assert _count(ch) == (2, 2)
    assert _amounts(ch)[bad["transaction_id"]] == bad["amount"]
    assert quarantine.files(staging.parent) == []


def test_old_duplicate_is_recognised_by_the_loader(ch, staging):  # noqa: F811
    """Покупка загружена больше суток назад: правило R5 её не помнит."""
    record = _record(0, transaction_date=(datetime.now(UTC) - timedelta(days=5)).isoformat())
    assert ClickHouseLoader(ch).load_paths([_stage_like_dag(staging.parent, [record])]) == 1
    ch.command(
        "ALTER TABLE transactions_raw UPDATE inserted_at = now() - INTERVAL 3 DAY WHERE 1 "
        "SETTINGS mutations_sync = 1"
    )
    entry = {"rule": "R5_deduplication", "reason": "duplicate", "record": record}
    (staging / "rejected_a.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")

    assert quarantine.main(["replay", "--all", *BY]) == 0
    assert _count(ch) == (1, 1)


@needs_kafka  # Schema Registry
def test_dead_letters_load_once_their_schema_is_registered(ch, staging, capsys):  # noqa: F811
    from confluent_kafka.schema_registry import SchemaRegistryClient
    from confluent_kafka.schema_registry.avro import AvroSerializer
    from confluent_kafka.serialization import MessageField, SerializationContext

    serializer = AvroSerializer(
        SchemaRegistryClient({"url": SCHEMA_REGISTRY}), AVRO_SCHEMA.read_text(encoding="utf-8")
    )
    record = _record(0)
    context = SerializationContext(f"it-{uuid.uuid4().hex}", MessageField.VALUE)
    values = [serializer(record, context), b"\x00\x7f\xff\xff\xff schema is not registered"]
    file = staging / "dead_letter_a.jsonl"
    file.write_text(
        "".join(
            json.dumps({"offset": i, "value": base64.b64encode(v).decode(), "error": "old"}) + "\n"
            for i, v in enumerate(values)
        ),
        encoding="utf-8",
    )

    assert quarantine.main(["replay", "dt=2026-12-20/dead_letter_a.jsonl", *BY]) == 1

    assert _amounts(ch) == {record["transaction_id"]: record["amount"]}
    [left] = quarantine.read(file)
    assert left["offset"] == 1 and "unknown schema id" in left["error"]
    assert (
        "загружено 1, уже были загружены 0, без согласия клиента 0, осталось в карантине 1"
        in capsys.readouterr().out
    )
