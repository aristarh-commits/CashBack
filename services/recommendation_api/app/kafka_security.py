"""How a service connects to Kafka: address, encryption, credentials.

The same file in every service that uses aiokafka — their images are built
separately and share no package; ``tests/integration/test_datastore_tls.py``
keeps the copies equal. By default there is no encryption: that is for
docker-compose and closed networks only.
"""

from __future__ import annotations

import ssl
from typing import Any, Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class KafkaConnection(BaseSettings):
    # A failed validation would otherwise print the password to the log.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    kafka_bootstrap_servers: str = "kafka:9092"
    kafka_security_protocol: Literal["PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"] = "PLAINTEXT"
    kafka_sasl_mechanism: Literal["SCRAM-SHA-512", "SCRAM-SHA-256", "PLAIN"] = "SCRAM-SHA-512"
    kafka_username: str = ""
    kafka_password: SecretStr = SecretStr("")
    # PEM file with the CAs that signed the datastores' certificates; empty —
    # the public ones of the system. The certificate is always verified.
    tls_ca_file: str = ""

    @model_validator(mode="after")
    def _sasl_needs_credentials(self) -> KafkaConnection:
        if self.kafka_security_protocol.startswith("SASL_") and not (
            self.kafka_username and self.kafka_password.get_secret_value()
        ):
            raise ValueError(
                f"KAFKA_SECURITY_PROTOCOL={self.kafka_security_protocol} "
                "needs KAFKA_USERNAME and KAFKA_PASSWORD"
            )
        return self

    def kafka_options(self) -> dict[str, Any]:
        """Keyword arguments every aiokafka client of the service starts with."""
        protocol = self.kafka_security_protocol
        options: dict[str, Any] = {
            "bootstrap_servers": self.kafka_bootstrap_servers,
            "security_protocol": protocol,
        }
        if protocol in ("SSL", "SASL_SSL"):
            options["ssl_context"] = ssl.create_default_context(cafile=self.tls_ca_file or None)
        if protocol.startswith("SASL_"):
            options["sasl_mechanism"] = self.kafka_sasl_mechanism
            options["sasl_plain_username"] = self.kafka_username
            options["sasl_plain_password"] = self.kafka_password.get_secret_value()
        return options
