"""Centralised configuration via pydantic-settings."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict

from app.kafka_security import KafkaConnection


class Settings(KafkaConnection):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Kafka (the connection itself — KafkaConnection)
    schema_registry_url: str = "http://schema-registry:8081"
    # Basic auth of the registry; empty — none.
    schema_registry_username: str = ""
    schema_registry_password: SecretStr = SecretStr("")
    kafka_topic_transactions: str = "transactions.raw"
    kafka_consumer_group: str = "cashback-etl-group"

    # ClickHouse
    clickhouse_host: str = "clickhouse"
    clickhouse_http_port: int = 8123
    clickhouse_user: str = "cashback"
    clickhouse_password: str = "cashback"
    clickhouse_db: str = "cashback"
    # HTTPS; the port must be the TLS one (8443), the CA — tls_ca_file.
    clickhouse_secure: bool = False

    # Postgres
    postgres_dsn: str = "postgresql://cashback:cashback@postgres:5432/cashback"

    # Redis
    redis_url: str = "redis://redis:6379/0"

    # Storage
    staging_dir: str = "/data/staging"
    # Loaded batches and resolved quarantine older than this are deleted
    # (app/staging_cleanup.py); what is still in quarantine never is.
    staging_retention_days: int = Field(default=30, ge=1)
    # DAG runs and task logs older than this are deleted (app/airflow_history.py).
    airflow_history_days: int = Field(default=30, ge=1)
    feature_ttl_seconds: int = 3600
    rfm_window_days: int = 90

    # Nightly reconciliation (app/reconcile.py). Purchases younger than
    # settle may still be on their way through transaction_listener.
    reconcile_lookback_days: int = 30
    reconcile_settle_minutes: int = 60

    def registry_options(self) -> dict[str, Any]:
        """The configuration of ``SchemaRegistryClient``."""
        url = self.schema_registry_url
        if self.schema_registry_username:
            # Not basic.auth.user.info: confluent-kafka 2.3.0, which Airflow's
            # constraints put into the image, refuses a password with a colon.
            password = self.schema_registry_password.get_secret_value()
            credentials = (
                quote(part, safe="") for part in (self.schema_registry_username, password)
            )
            url = url.replace("://", f"://{':'.join(credentials)}@", 1)
        options: dict[str, Any] = {"url": url}
        if self.tls_ca_file:
            options["ssl.ca.location"] = self.tls_ca_file
        return options


def get_settings() -> Settings:
    return Settings()
