"""Encryption and credentials of the datastore connections.

``app/kafka_security.py`` is the same file in every service with aiokafka;
real servers are in ``tests/integration/test_secure_connections.py``.
"""

from __future__ import annotations

import ssl

import pytest
from app import clickhouse, kafka_security
from app.settings import Settings
from pydantic import ValidationError

SASL = {
    "KAFKA_SECURITY_PROTOCOL": "SASL_SSL",
    "KAFKA_USERNAME": "etl",
    "KAFKA_PASSWORD": "kafka-secret-word",
}


@pytest.fixture
def env(monkeypatch):
    def _set(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return _set


def test_by_default_nothing_is_encrypted(env):
    cfg = env(KAFKA_BOOTSTRAP_SERVERS="kafka:9092", SCHEMA_REGISTRY_URL="http://sr:8081")
    assert cfg.kafka_options() == {
        "bootstrap_servers": "kafka:9092",
        "security_protocol": "PLAINTEXT",
    }
    assert cfg.registry_options() == {"url": "http://sr:8081"}


def test_sasl_ssl(env):
    options = env(**SASL).kafka_options()
    assert options["security_protocol"] == "SASL_SSL"
    assert options["sasl_mechanism"] == "SCRAM-SHA-512"
    assert options["sasl_plain_username"] == "etl"
    assert options["sasl_plain_password"] == "kafka-secret-word"
    # The server's certificate and name are always checked.
    context = options["ssl_context"]
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname


def test_ssl_sends_no_password(env):
    options = env(**{**SASL, "KAFKA_SECURITY_PROTOCOL": "SSL"}).kafka_options()
    assert "ssl_context" in options
    assert not [name for name in options if name.startswith("sasl_")]


@pytest.mark.parametrize("missing", ["KAFKA_USERNAME", "KAFKA_PASSWORD"])
def test_sasl_without_credentials_does_not_start(env, missing):
    with pytest.raises(ValidationError, match="needs KAFKA_USERNAME and KAFKA_PASSWORD") as error:
        env(**{**SASL, missing: ""})
    assert "kafka-secret-word" not in str(error.value)


@pytest.mark.parametrize("name", ["KAFKA_SECURITY_PROTOCOL", "KAFKA_SASL_MECHANISM"])
def test_a_typo_does_not_start(env, name):
    with pytest.raises(ValidationError, match=name.lower()):
        env(**{**SASL, name: "TLS"})


def test_own_ca_goes_to_every_client(env, monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(kafka_security.ssl, "create_default_context", lambda **kw: seen.update(kw))
    monkeypatch.setattr("clickhouse_connect.get_client", lambda **kw: seen.update(kw))
    cfg = env(
        **SASL,
        TLS_CA_FILE="/ca.crt",
        CLICKHOUSE_SECURE="true",
        CLICKHOUSE_HTTP_PORT="8443",
        SCHEMA_REGISTRY_USERNAME="reader",
        SCHEMA_REGISTRY_PASSWORD="p:w",
    )
    cfg.kafka_options()
    assert seen == {"cafile": "/ca.crt"}
    clickhouse.connect(cfg)
    assert (seen["secure"], seen["port"], seen["ca_cert"]) == (True, 8443, "/ca.crt")
    assert cfg.registry_options() == {
        "url": "http://reader:p%3Aw@schema-registry:8081",
        "ssl.ca.location": "/ca.crt",
    }
