"""Личные данные: обезличивание клиента и список клиентов с согласием

Удалить клиента было нельзя: ``ON DELETE CASCADE`` стёр бы вместе с ним журнал
начислений. Поэтому клиента обезличивают: журнал остаётся, но записан на новый
номер, который ни на кого не указывает.

* ``erasure_requests`` — кто, когда и на каком основании попросил обезличить.
  Строки не удаляются. После исполнения ``user_id`` в них — новый номер.
* ``erasure_waits_for(user)`` — что мешает исполнить запрос сейчас: ``payout`` —
  есть начисленный, но не выплаченный кэшбэк (без номера его некому выплатить),
  ``operations`` — покупка клиента ждёт решения на странице «Операции».
* ``anonymise_customer(request)`` — исполняет запрос в Postgres. На новый номер
  переходят начисления, предложения, возвраты, согласия и участие в A/B-тестах:
  по ним сходятся бюджеты и считается аналитика. Удаляются номер клиента, сегмент,
  оценка, отключённые категории, причины отказов и копии отложенных сообщений.
* ``users.anonymised_at`` — отличает обезличенного от настоящего клиента.
* ``consented_users`` — у кого последнее согласие GRANTED. ETL берёт в анализ
  покупки только этих клиентов.

Порядок выката: миграция — до новых ETL, transaction_listener и campaign_manager.
ETL обновляют до ближайшей ночи: прежний не заполняет в ClickHouse список клиентов
с согласием, и расчёты у него будут пустыми.

Revision ID: 031
Revises: 030
Create Date: 2026-12-26
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "031"
down_revision: Union[str, None] = "030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CONSENTED_SQL = """
CREATE VIEW consented_users AS
SELECT u.user_id
  FROM users u
 CROSS JOIN LATERAL (
        SELECT uc.status
          FROM user_consents uc
         WHERE uc.user_id = u.user_id
           AND uc.consent_type = 'personalised_cashback'
         ORDER BY uc.created_at DESC, uc.consent_id DESC
         LIMIT 1
  ) latest
 WHERE latest.status = 'GRANTED';
"""

_WAITS_SQL = """
CREATE FUNCTION erasure_waits_for(p_user_id UUID) RETURNS TEXT[] AS $$
    SELECT array_remove(ARRAY[
        CASE WHEN EXISTS (SELECT 1 FROM cashback_accruals
                           WHERE user_id = p_user_id AND status = 'PENDING')
             THEN 'payout' END,
        CASE WHEN EXISTS (SELECT 1 FROM unpaid_purchases_open WHERE user_id = p_user_id)
               OR EXISTS (SELECT 1 FROM dead_letters_open
                           WHERE event ->> 'user_id' = p_user_id::text)
             THEN 'operations' END
    ]::TEXT[], NULL)
$$ LANGUAGE sql STABLE;
"""

# FOR UPDATE клиента не даёт добавить ему строк, пока их переносят.
_ANONYMISE_SQL = """
CREATE FUNCTION anonymise_customer(p_request_id UUID) RETURNS BOOLEAN AS $$
DECLARE
    v_user UUID;
    v_new  UUID := gen_random_uuid();
BEGIN
    SELECT user_id INTO v_user FROM erasure_requests
     WHERE request_id = p_request_id AND status = 'WAITING' FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    PERFORM 1 FROM users WHERE user_id = v_user FOR UPDATE;
    IF cardinality(erasure_waits_for(v_user)) > 0 THEN
        RETURN false;
    END IF;

    INSERT INTO users (user_id, external_id, anonymised_at)
    VALUES (v_new, 'anon-' || v_new, now());
    UPDATE cashback_accruals SET user_id = v_new WHERE user_id = v_user;
    UPDATE recommendations   SET user_id = v_new WHERE user_id = v_user;
    UPDATE user_consents     SET user_id = v_new WHERE user_id = v_user;
    UPDATE purchase_refunds  SET user_id = v_new WHERE user_id = v_user;
    UPDATE ab_assignments    SET user_id = v_new WHERE user_id = v_user;
    UPDATE erasure_requests  SET user_id = v_new WHERE user_id = v_user;
    DELETE FROM accrual_refusals WHERE user_id = v_user;
    DELETE FROM dead_letters WHERE event ->> 'user_id' = v_user::text;
    DELETE FROM users WHERE user_id = v_user;

    -- Согласие могли вернуть, пока запрос ждал. Новый номер — не клиент: его не
    -- должно быть ни в охвате кампаний, ни среди клиентов с согласием.
    INSERT INTO user_consents (user_id, consent_type, status, document_version)
    SELECT v_new, 'personalised_cashback', 'REVOKED', 'обезличен'
     WHERE EXISTS (SELECT 1 FROM consented_users WHERE user_id = v_new);
    UPDATE erasure_requests SET status = 'DONE', finished_at = now()
     WHERE request_id = p_request_id;
    RETURN true;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.add_column("users", sa.Column("anonymised_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.execute(_CONSENTED_SQL)
    op.create_table(
        "erasure_requests",
        sa.Column("request_id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        # Без внешнего ключа: журнал не должен исчезнуть вместе с клиентом.
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        # Почта — копией: журнал читается и после удаления учётной записи.
        sa.Column("requested_by", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.user_id", ondelete="SET NULL"), nullable=True),
        sa.Column("requested_by_email", sa.String(255), nullable=False),
        sa.Column("requested_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("status", sa.String(9), nullable=False, server_default=sa.text("'WAITING'")),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('WAITING', 'DONE', 'CANCELLED')",
                           name="ck_erasure_requests_status"),
        sa.CheckConstraint("(status = 'WAITING') = (finished_at IS NULL)",
                           name="ck_erasure_requests_finished"),
    )
    op.create_index("uq_erasure_requests_waiting", "erasure_requests", ["user_id"],
                    unique=True, postgresql_where=sa.text("status = 'WAITING'"))
    op.execute(_WAITS_SQL)
    op.execute(_ANONYMISE_SQL)
    op.execute(
        "INSERT INTO etl_stage_success (stage) VALUES ('personal_data') ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    # Обезличенное не восстанавливается; журнал запросов исчезает.
    op.execute("DELETE FROM etl_stage_success WHERE stage = 'personal_data'")
    op.execute("DROP FUNCTION anonymise_customer(UUID);")
    op.execute("DROP FUNCTION erasure_waits_for(UUID);")
    op.drop_table("erasure_requests")
    op.execute("DROP VIEW consented_users;")
    op.drop_column("users", "anonymised_at")
