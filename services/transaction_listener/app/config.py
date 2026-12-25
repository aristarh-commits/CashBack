"""Pydantic-settings configuration for the transaction listener."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from pydantic import Field, SecretStr
from pydantic_settings import SettingsConfigDict

from app.kafka_security import KafkaConnection


class Settings(KafkaConnection):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ---- General ----------------------------------------------------
    log_level: str = "INFO"
    metrics_port: int = 9100

    # ---- Kafka (the connection itself — KafkaConnection) ---------------
    schema_registry_url: str = "http://schema-registry:8081"
    # Basic auth of the registry; empty — none.
    schema_registry_username: str = ""
    schema_registry_password: SecretStr = SecretStr("")

    transactions_topic: str = "transactions.raw"
    refunds_topic: str = "transactions.refunds"
    accruals_topic: str = "cashback.accrued"
    recommendations_topic: str = "recommendations.created"

    consumer_group_accrual: str = "cashback-accrual-group"
    consumer_group_notify: str = "cashback-notify-group"

    poll_timeout_ms: int = 100
    batch_size: int = 500

    # ---- Accrual delivery (stage C, B45) ------------------------------
    # Messages that can never be accrued (undecodable, missing/invalid
    # fields) go here — raw key/value, the error in headers. Created on
    # demand with this replication factor; so is ``refunds_topic``, at start.
    dlq_topic: str = "transactions.accrual.dlq"
    dlq_replication_factor: int = 1
    # Pause before re-reading a batch after a retryable failure, and before
    # restarting a crashed consumer loop: initial, doubled up to max.
    retry_backoff_initial_s: float = 1.0
    retry_backoff_max_s: float = 30.0
    # A purchase that fails with an error nobody anticipated goes to the DLQ
    # after this many attempts (5 — 15 s of the pauses above), so that the
    # purchases behind it are not held up. An outage is not counted.
    unexpected_error_attempts: int = Field(default=5, ge=1)

    # ---- Late purchases -----------------------------------------------
    # A purchase without a Redis offer key that is at least this old is looked
    # up in Postgres: its key may have expired since. Younger ones cost only the
    # Redis read — mobile_api keeps the key for accepted_offer_grace_s (600 s)
    # after the offer expires, which must stay above this value.
    late_purchase_after_s: float = 60.0

    # ---- Purchases dated in the future ----------------------------------
    # The producer's clock may be this far ahead (the ETL validator allows the
    # same 5 minutes). A purchase dated later goes to the DLQ; replayed after
    # that time it is processed as usual.
    future_purchase_tolerance_s: float = Field(default=300.0, ge=0)

    # ---- Outbox (cashback.accrued) --------------------------------------
    outbox_batch_size: int = 100
    # The engine wakes the relay after each accrual; the poll is for events a
    # crashed replica left behind.
    outbox_poll_interval_s: float = 5.0
    outbox_send_timeout_s: float = 10.0

    # ---- Page "Операции" of the admin panel ------------------------------
    # How often to look for a new request, and for the DLQ topic until the
    # first dead letter creates it.
    operations_poll_interval_s: float = Field(default=3.0, gt=0)
    consumer_group_dlq: str = "cashback-accrual-dlq-copy"

    # ---- Postgres ---------------------------------------------------
    postgres_dsn: str = "postgresql+asyncpg://cashback:cashback@postgres:5432/cashback"
    # A hung connection must fail (and be retried), not stall the partition.
    postgres_command_timeout_s: float = 30.0

    # ---- Redis ------------------------------------------------------
    redis_url: str = "redis://redis:6379/0"
    redis_socket_timeout_s: float = 5.0
    accepted_offer_key_fmt: str = "accepted_offers:{user_id}:{mcc_code}"

    # ---- Notification ----------------------------------------------
    template_dir: str = "/app/app/notification/templates"
    sent_emails_dir: str = "/tmp/sent_emails"
    fcm_endpoint: str = "https://fcm.googleapis.com/fcm/send"
    fcm_token: str = ""  # demo deployment uses an empty token
    sms_endpoint: str = ""  # stub
    notification_default_channels: list[str] = Field(
        default_factory=lambda: ["push", "in_app", "email", "sms"]
    )

    # ---- OST -------------------------------------------------------
    ost_key_fmt: str = "ost:{user_id}"
    ost_default_active_hours: list[int] = Field(
        default_factory=lambda: list(range(8, 22))  # 08:00 — 22:00 local
    )
    ost_max_defer_hours: int = 18
    # Clients have no time zone of their own; the bank's one is assumed.
    ost_timezone: str = "Europe/Moscow"

    def registry_options(self) -> dict[str, Any]:
        """The configuration of ``SchemaRegistryClient``."""
        options: dict[str, Any] = {"url": self.schema_registry_url}
        if self.tls_ca_file:
            options["ssl.ca.location"] = self.tls_ca_file
        if self.schema_registry_username:
            password = self.schema_registry_password.get_secret_value()
            options["basic.auth.user.info"] = f"{self.schema_registry_username}:{password}"
        return options


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
