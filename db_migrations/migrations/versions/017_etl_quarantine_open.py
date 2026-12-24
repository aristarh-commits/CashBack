"""Алерты: сколько записей лежит в карантине ETL

Записи, которые ETL не смог загрузить, лежат файлами на его томе, и Prometheus
их не видит. ``etl_quarantine_open`` — их число по видам: его пишет ETL после
каждого запуска и после команд ``python -m app.quarantine``
(services/etl/app/quarantine.py), а campaign_manager отдаёт метрикой
``etl_quarantine_open`` — так же, как находки ночной сверки (миграция 013).

``kind`` — начало имени файла: ``dead_letter``, ``rejected``, ``ch_rejected``.
Повторные доставки не считаются: такая покупка уже загружена.

Порядок выката: миграция → ETL и campaign_manager. Без таблицы запуск ETL
красный на ``report_quarantine`` (покупки при этом загружены).

Revision ID: 017
Revises: 016
Create Date: 2026-12-23
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "017"
down_revision: Union[str, None] = "016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "etl_quarantine_open",
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("entries", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("entries >= 0", name="ck_etl_quarantine_open_entries"),
    )


def downgrade() -> None:
    op.drop_table("etl_quarantine_open")
