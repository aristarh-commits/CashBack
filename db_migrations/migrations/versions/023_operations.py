"""Страница «Операции»: очередь действий администратора и что показывать.

Покупки без кэшбэка и отложенные покупки раньше разбирали командами в
контейнерах. Теперь администратор делает это на странице, а исполняют те же
сервисы, что и раньше, — между ними стоит очередь:

* ``operation_requests`` — действие администратора. Она же журнал: кто, что,
  когда, почему и чем кончилось; строки не удаляются. Ждать по одной цели может
  только одно действие. Исполняют transaction_listener (``unpaid``,
  ``dead_letter``) и DAG ``cashback_operations`` (``quarantine``); закрытие
  находок и сообщений campaign_manager делает сразу;
* ``dead_letters`` — копия топика DLQ начислений, её ведёт transaction_listener.
  Разобранное по-прежнему помнит ``dead_letters_closed``, представление
  ``dead_letters_open`` показывает остальное;
* ``etl_quarantine_files`` — файлы карантина ETL, которые ждут разбора: их
  список обновляется вместе с числами ``etl_quarantine_open``.

Порядок выката: миграция — до новых transaction_listener, campaign_manager и
ETL. Прежние версии на новой схеме работают.

Revision ID: 023
Revises: 022
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "023"
down_revision: Union[str, None] = "022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# letter_id — цель действия: смещение само по себе не годится, после пересоздания
# топика его получит другое сообщение.
OPEN_VIEW = """
CREATE VIEW dead_letters_open AS
SELECT d.*,
       d.partition_id || ':' || d.message_offset || '@'
           || (EXTRACT(EPOCH FROM d.message_at) * 1000)::bigint AS letter_id
  FROM dead_letters d
 WHERE NOT EXISTS (SELECT 1 FROM dead_letters_closed c
                    WHERE c.topic = d.topic
                      AND c.partition_id = d.partition_id
                      AND c.message_offset = d.message_offset
                      AND c.message_at = d.message_at);
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")  # FK берёт блокировку admin_users
    op.create_table(
        "operation_requests",
        sa.Column("request_id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("object", sa.String(16), nullable=False),
        sa.Column("action", sa.String(8), nullable=False),
        sa.Column("target", sa.String(512), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        # Почта — копией: журнал читается и после удаления учётной записи.
        sa.Column("requested_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.user_id", ondelete="SET NULL"), nullable=True),
        sa.Column("requested_by_email", sa.String(255), nullable=False),
        sa.Column("requested_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("status", sa.String(8), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint("object IN ('unpaid', 'dead_letter', 'quarantine')",
                           name="ck_operation_requests_object"),
        sa.CheckConstraint("action IN ('retry', 'close')", name="ck_operation_requests_action"),
        sa.CheckConstraint("status IN ('PENDING', 'DONE', 'FAILED')",
                           name="ck_operation_requests_status"),
        sa.CheckConstraint("(action = 'close') = (reason IS NOT NULL)",
                           name="ck_operation_requests_closed_with_reason"),
        sa.CheckConstraint(
            "(status = 'PENDING') = (finished_at IS NULL) "
            "AND (status = 'PENDING') = (result IS NULL)",
            name="ck_operation_requests_finished_with_result",
        ),
    )
    op.create_index("uq_operation_requests_pending", "operation_requests", ["object", "target"],
                    unique=True, postgresql_where=sa.text("status = 'PENDING'"))
    op.create_index("ix_operation_requests_requested_at", "operation_requests", ["requested_at"])

    op.create_table(
        "dead_letters",
        sa.Column("topic", sa.String(249), nullable=False),
        sa.Column("partition_id", sa.Integer(), nullable=False),
        sa.Column("message_offset", sa.BigInteger(), nullable=False),
        sa.Column("message_at", sa.TIMESTAMP(timezone=True), nullable=False),
        # Топик, откуда сообщение отложили: по нему покупку отличают от возврата.
        sa.Column("source_topic", sa.String(249), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        # Поля покупки или возврата; NULL — содержимое не прочитать.
        sa.Column("event", postgresql.JSONB(), nullable=True),
        sa.Column("value", sa.LargeBinary(), nullable=True),
        sa.Column("copied_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("topic", "partition_id", "message_offset", "message_at"),
    )
    op.execute(OPEN_VIEW)

    op.create_table(
        "etl_quarantine_files",
        sa.Column("file", sa.String(512), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("entries", sa.Integer(), nullable=False),
        sa.Column("reasons", postgresql.JSONB(), nullable=False),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("entries > 0", name="ck_etl_quarantine_files_entries"),
    )


def downgrade() -> None:
    # Вместе с таблицей исчезает журнал действий; сами покупки и начисления — нет.
    op.drop_table("etl_quarantine_files")
    op.execute("DROP VIEW dead_letters_open;")
    op.drop_table("dead_letters")
    op.drop_table("operation_requests")
