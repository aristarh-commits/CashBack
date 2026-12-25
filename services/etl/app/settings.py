"""Centralised configuration via pydantic-settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Kafka
    kafka_bootstrap_servers: str = "kafka:9092"
    schema_registry_url: str = "http://schema-registry:8081"
    kafka_topic_transactions: str = "transactions.raw"
    kafka_consumer_group: str = "cashback-etl-group"

    # ClickHouse
    clickhouse_host: str = "clickhouse"
    clickhouse_http_port: int = 8123
    clickhouse_user: str = "cashback"
    clickhouse_password: str = "cashback"
    clickhouse_db: str = "cashback"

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


def get_settings() -> Settings:
    return Settings()
