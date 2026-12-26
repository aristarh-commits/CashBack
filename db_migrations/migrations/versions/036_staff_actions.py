"""Журнал действий сотрудников

До 036 кто завёл учётку, поменял права или удалил кампанию, было видно только в
логах контейнера, и то не всегда: удаление кампании записывалось без автора.

* ``staff_actions`` — одно действие, одна строка: кто (``actor_id``,
  ``actor_email``), что (``action``), над чем (``target``, ``target_id``), какие
  поля изменились (``changes``) и причина (``note``). campaign_manager пишет её
  той же транзакцией, что и само действие: не записалось одно — не выполнится и
  другое;
* записи не меняются и не удаляются: это держит триггер, а не только
  приложение. По той же причине здесь нет внешних ключей — журнал не должен ни
  мешать удалять черновики, ни терять строки вместе с ними;
* клиента журнал называет только ``target_id`` (его UUID): номер в банке берётся
  из ``users`` при чтении, поэтому обезличивание действует и на журнал.

Порядок выката: миграция — до campaign_manager. Прежний campaign_manager на новой
схеме работает, но журнал не ведёт.

Revision ID: 036
Revises: 035
Create Date: 2026-12-26
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "036"
down_revision: Union[str, None] = "035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "staff_actions",
        sa.Column("action_id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        # NULL — действие выполнено командой, а не сотрудником в админке.
        sa.Column("actor_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_email", sa.String(255), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target", sa.Text, nullable=True),
        sa.Column("target_id", sa.String(64), nullable=True),
        sa.Column("changes", postgresql.JSONB, nullable=False, server_default="[]"),
        sa.Column("note", sa.Text, nullable=True),
        sa.CheckConstraint(r"action ~ '^[a-z]+\.[a-z_]+$'", name="ck_staff_action_code"),
    )
    op.execute(
        """
        CREATE FUNCTION staff_actions_are_final() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'staff_actions is append-only: % is not allowed', TG_OP
                  USING ERRCODE = 'integrity_constraint_violation',
                        CONSTRAINT = 'staff_actions_are_final';
        END
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_staff_actions_are_final
        BEFORE UPDATE OR DELETE OR TRUNCATE ON staff_actions
        FOR EACH STATEMENT EXECUTE FUNCTION staff_actions_are_final();
        """
    )


def downgrade() -> None:
    op.drop_table("staff_actions")
    op.execute("DROP FUNCTION staff_actions_are_final()")
