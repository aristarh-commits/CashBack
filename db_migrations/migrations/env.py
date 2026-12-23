"""Alembic environment for the CashBack OLTP database."""

from __future__ import annotations

import os
import re
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

dsn = os.getenv("POSTGRES_DSN")
if dsn:
    # Драйвер — всегда psycopg2, даже если DSN взят у сервисов (asyncpg).
    dsn = re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg2://", dsn)
    # ConfigParser трактует «%» как подстановку, а он есть в любом пароле,
    # закодированном для URL («%40»).
    config.set_main_option("sqlalchemy.url", dsn.replace("%", "%%"))

target_metadata = None


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
