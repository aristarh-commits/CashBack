"""The ClickHouse client every task and command of the ETL uses."""

from __future__ import annotations

from typing import Any

from app.settings import Settings


def connect(cfg: Settings) -> Any:
    import clickhouse_connect  # deferred: the DAG file is parsed every few seconds

    return clickhouse_connect.get_client(
        host=cfg.clickhouse_host,
        port=cfg.clickhouse_http_port,
        username=cfg.clickhouse_user,
        password=cfg.clickhouse_password,
        database=cfg.clickhouse_db,
        secure=cfg.clickhouse_secure,
        ca_cert=cfg.tls_ca_file or None,
    )
