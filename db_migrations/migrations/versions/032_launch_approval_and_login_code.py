"""Защита запуска: второй сотрудник и одноразовый код при входе

Раньше один сотрудник мог создать кампанию с любым бюджетом и сам её запустить, а
для входа хватало пароля.

``cashback_campaigns`` — запуск черновика в два шага:

* ``submitted_by``, ``submitted_at`` — кто и когда отправил черновик на запуск. Правка
  черновика их сбрасывает: подтверждают ровно то, что отправлено;
* ``approved_by``, ``approved_at`` — кто запустил. Ограничение
  ``ck_campaign_two_people``: это не автор кампании и не тот, кто её отправил;
* ``return_reason`` — почему черновик вернули автору.

У кампаний, запущенных раньше, эти столбцы пусты. Пауза и её снятие подтверждения
не требуют: условия запущенной кампании не меняются.

``admin_users`` — код из приложения-аутентификатора (TOTP, RFC 6238):

* ``totp_secret`` — ключ, зашифрованный campaign_manager; без ``totp_confirmed_at``
  он ещё не подтверждён кодом и входа не меняет;
* ``totp_last_step`` — последний принятый интервал: второй раз код не сработает.

Порядок выката: миграция, затем campaign_manager и фронтенд. Прежний
campaign_manager на новой схеме работает и запускает кампании по-старому.

Revision ID: 032
Revises: 031
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "032"
down_revision: Union[str, None] = "031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "5s"


def _employee(name: str) -> sa.Column:
    return sa.Column(
        name,
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("admin_users.user_id", ondelete="SET NULL"),
        nullable=True,
    )


def _moment(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


CAMPAIGN_COLUMNS = (
    _employee("submitted_by"),
    _moment("submitted_at"),
    _employee("approved_by"),
    _moment("approved_at"),
    sa.Column("return_reason", sa.Text, nullable=True),
)
USER_COLUMNS = (
    sa.Column("totp_secret", sa.Text, nullable=True),
    _moment("totp_confirmed_at"),
    sa.Column("totp_last_step", sa.BigInteger, nullable=True),
)


def upgrade() -> None:
    op.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}';")
    for column in CAMPAIGN_COLUMNS:
        op.add_column("cashback_campaigns", column.copy())
    for column in USER_COLUMNS:
        op.add_column("admin_users", column.copy())
    op.create_check_constraint(
        "ck_campaign_two_people",
        "cashback_campaigns",
        "approved_by <> created_by AND approved_by <> submitted_by",
    )
    op.create_check_constraint(
        "ck_admin_user_code", "admin_users", "totp_confirmed_at IS NULL OR totp_secret IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_constraint("ck_admin_user_code", "admin_users")
    op.drop_constraint("ck_campaign_two_people", "cashback_campaigns")
    for column in reversed(USER_COLUMNS):
        op.drop_column("admin_users", column.name)
    for column in reversed(CAMPAIGN_COLUMNS):
        op.drop_column("cashback_campaigns", column.name)
