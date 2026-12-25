"""Integration: ни один клиент Kafka, Schema Registry и ClickHouse не обходит
настройки шифрования.

Без контейнеров, по исходникам. Сами настройки проверены на настоящих серверах:
services/etl/tests/integration/test_secure_connections.py и смоук Kubernetes.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SERVICES = Path(__file__).resolve().parents[2] / "services"
SOURCES = sorted([*SERVICES.glob("*/app/**/*.py"), *SERVICES.glob("*/dags/*.py")])
KAFKA_CLIENTS = {"AIOKafkaConsumer", "AIOKafkaProducer", "AIOKafkaAdminClient"}


def _calls(names: set[str]):
    """Вызовы ``name(…)``, ``module.name(…)`` и ``(factory or name)(…)``."""
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            called = {
                getattr(part, "id", getattr(part, "attr", None))
                for part in ast.walk(node.func)
                if isinstance(part, ast.Name | ast.Attribute)
            }
            if called & names:
                yield f"{path.relative_to(SERVICES)}:{node.lineno}", node


def test_kafka_security_is_one_file_in_every_service():
    users = {
        path.relative_to(SERVICES).parts[0]
        for path in SOURCES
        if "from aiokafka" in path.read_text(encoding="utf-8")
    }
    copies = {name: (SERVICES / name / "app/kafka_security.py").read_text() for name in users}
    assert len(copies) == 5
    assert len(set(copies.values())) == 1, "копии app/kafka_security.py разошлись"


def test_every_kafka_client_takes_the_common_options():
    calls = list(_calls(KAFKA_CLIENTS))
    assert len(calls) >= 12
    for where, call in calls:
        keywords = [keyword.arg for keyword in call.keywords]
        assert None in keywords, f"{where}: нет **kafka_options()"
        assert "bootstrap_servers" not in keywords, f"{where}: адрес в обход kafka_options()"


def test_every_registry_client_takes_the_common_options():
    calls = list(_calls({"SchemaRegistryClient"}))
    assert len(calls) == 3
    for where, call in calls:
        assert not isinstance(call.args[0], ast.Dict), f"{where}: адрес в обход настроек"


def test_every_clickhouse_client_can_be_encrypted():
    calls = list(_calls({"get_client"}))
    assert len(calls) == 3  # выдача, ETL, обучение; миграции ходят по HTTP сами
    for where, call in calls:
        assert {"secure", "ca_cert"} <= {keyword.arg for keyword in call.keywords}, where
