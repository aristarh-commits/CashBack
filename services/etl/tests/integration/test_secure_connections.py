"""Encrypted connections on real servers: Kafka SASL_SSL and ClickHouse HTTPS.

The servers present a certificate signed by a CA of our own (``stack.sh``, or
any stand described by the ``ETL_IT_*`` variables below). ``ETL_IT_TLS_DIR``
holds ``ca.crt`` and the server's ``tls.crt`` / ``tls.key``: the Schema Registry
with HTTPS and a password is a stub that uses the same pair.

``app/kafka_security.py`` is the same file in every service, so what is shown
here for its options holds for all of them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import ssl
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import KafkaConnectionError, KafkaError
from app import clickhouse
from app.kafka_consumer import ExtractManifest, commit_offsets, consumer_group_lag
from app.settings import Settings
from confluent_kafka.schema_registry import SchemaRegistryClient

BOOTSTRAP = os.getenv("ETL_IT_KAFKA_SECURE_BOOTSTRAP")
HTTPS_PORT = os.getenv("ETL_IT_CLICKHOUSE_HTTPS_PORT")
TLS_DIR = os.getenv("ETL_IT_TLS_DIR", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (BOOTSTRAP and HTTPS_PORT and TLS_DIR),
        reason="ETL_IT_KAFKA_SECURE_BOOTSTRAP / ETL_IT_CLICKHOUSE_HTTPS_PORT / "
        "ETL_IT_TLS_DIR are not set",
    ),
]

SCRAM = {"kafka_username": "cashback", "kafka_password": "scram-password"}
PLAIN = {
    "kafka_sasl_mechanism": "PLAIN",
    "kafka_username": "plain",
    "kafka_password": "pl @/%:#?+1",
}


def settings(**override) -> Settings:
    values = {
        "kafka_bootstrap_servers": BOOTSTRAP,
        "kafka_security_protocol": "SASL_SSL",
        **SCRAM,
        "tls_ca_file": f"{TLS_DIR}/ca.crt",
        "clickhouse_host": "localhost",
        "clickhouse_http_port": HTTPS_PORT,
        "clickhouse_user": os.getenv("ETL_IT_CLICKHOUSE_USER", "cashback"),
        "clickhouse_password": os.getenv("ETL_IT_CLICKHOUSE_PASSWORD", "cashback"),
        "clickhouse_db": "default",
        "clickhouse_secure": True,
        **override,
    }
    return Settings(**values)


@pytest.mark.parametrize("credentials", [SCRAM, PLAIN], ids=["SCRAM-SHA-512", "PLAIN"])
async def test_every_kafka_client_works_over_sasl_ssl(credentials):
    kafka = settings(**credentials).kafka_options()
    topic = f"it.secure.{uuid.uuid4().hex[:8]}"
    group = f"it-secure-{uuid.uuid4().hex[:8]}"

    admin = AIOKafkaAdminClient(**kafka)
    await admin.start()
    try:
        await admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=1)])
    finally:
        await admin.close()

    producer = AIOKafkaProducer(**kafka)
    await producer.start()
    try:
        await producer.send_and_wait(topic, b"first")
        await producer.send_and_wait(topic, b"second")
    finally:
        await producer.stop()

    consumer = AIOKafkaConsumer(topic, **kafka, group_id=group, auto_offset_reset="earliest")
    await consumer.start()
    try:
        async with asyncio.timeout(20):
            assert [(await consumer.getone()).value for _ in range(2)] == [b"first", b"second"]
    finally:
        await consumer.stop()

    # The ETL's own helpers take the same options.
    fresh = f"{group}-etl"
    assert await consumer_group_lag(topic, fresh, kafka) == {0: 2}
    manifest = ExtractManifest(topic=topic, group_id=fresh, offsets={0: 1})
    assert await commit_offsets(manifest, kafka) == {0: 1}
    assert await consumer_group_lag(topic, fresh, kafka) == {0: 1}


@pytest.mark.parametrize(
    "broken",
    [
        {"kafka_password": "wrong"},
        {"tls_ca_file": ""},  # the certificate is not signed by a public CA
        {"kafka_security_protocol": "SASL_PLAINTEXT"},
        {"kafka_security_protocol": "PLAINTEXT"},
    ],
    ids=["password", "unknown CA", "SASL without TLS", "no encryption"],
)
async def test_kafka_refuses_what_does_not_match(broken):
    producer = AIOKafkaProducer(**settings(**broken).kafka_options(), request_timeout_ms=3000)
    with pytest.raises((KafkaConnectionError, KafkaError)):
        async with asyncio.timeout(20):
            await producer.start()
    await producer.stop()


def test_clickhouse_over_https():
    assert clickhouse.connect(settings()).command("SELECT 1") == 1


@pytest.mark.parametrize(
    "broken",
    [{"tls_ca_file": ""}, {"clickhouse_secure": False}],
    ids=["unknown CA", "HTTP to the HTTPS port"],
)
def test_clickhouse_refuses_what_does_not_match(broken):
    with pytest.raises(Exception, match="(?i)certificate|ssl|connection|HTTP"):
        clickhouse.connect(settings(**broken))


@pytest.fixture
def registry_url():
    """Schema Registry with HTTPS and basic auth, one schema inside."""
    expected = "Basic " + base64.b64encode(b"reader:sr @/%:#?+").decode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 — named by http.server
            allowed = self.headers.get("Authorization") == expected
            body = {"schema": '"string"'} if allowed else {"error_code": 401, "message": "no"}
            data = json.dumps(body).encode()
            self.send_response(200 if allowed else 401)
            self.send_header("Content-Type", "application/vnd.schemaregistry.v1+json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(f"{TLS_DIR}/tls.crt", f"{TLS_DIR}/tls.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_port}"
    server.shutdown()


def test_schema_registry_over_https_with_a_password(registry_url):
    access = {
        "schema_registry_url": registry_url,
        "schema_registry_username": "reader",
        "schema_registry_password": "sr @/%:#?+",
    }
    options = settings(**access).registry_options()
    assert SchemaRegistryClient(options).get_schema(1).schema_str == '"string"'

    wrong = settings(**{**access, "schema_registry_password": "wrong"}).registry_options()
    with pytest.raises(Exception, match="401"):
        SchemaRegistryClient(wrong).get_schema(1)
    with pytest.raises(Exception, match="(?i)certificate"):
        SchemaRegistryClient(settings(**access, tls_ca_file="").registry_options()).get_schema(1)
