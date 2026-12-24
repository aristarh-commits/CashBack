"""Страница «Операции»: ошибочное закрытие можно отменить.

Находку или отложенную покупку закрывают без обработки, и вернуть её можно было
только в базе или на томе ETL. Теперь для этого есть третье действие —
``reopen``:

* ``operation_requests`` принимает его; причина, как и у ``retry``, не нужна;
* ``operation_requests_reopenable`` — закрытия из журнала, которые ещё можно
  отменить: после них с этой целью ничего не сделали. Находку — если за
  покупку и по её офферу не начислили и по офферу нет другой открытой находки
  (платят по нему один раз); сообщение DLQ — если закрыто именно вручную. Что
  с файлом карантина, знает только ETL: он ответит сам.

Порядок выката: миграция → ETL → campaign_manager. Прежний ETL принял бы
``reopen`` за повторную загрузку и ответил бы, что файл уже разобран.

Revision ID: 024
Revises: 023
Create Date: 2026-12-24
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "024"
down_revision: Union[str, None] = "023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

REOPENABLE_VIEW = """
CREATE VIEW operation_requests_reopenable AS
SELECT r.request_id, r.object, r.target
  FROM operation_requests r
 WHERE r.action = 'close'
   AND r.status = 'DONE'
   AND NOT EXISTS (SELECT 1 FROM operation_requests later
                    WHERE later.object = r.object
                      AND later.target = r.target
                      AND later.status = 'DONE'
                      AND later.finished_at > r.finished_at)
   AND CASE r.object
       WHEN 'unpaid' THEN EXISTS (
            SELECT 1 FROM unpaid_purchases u
             WHERE u.transaction_id = r.target
               AND u.dismissed_at IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM cashback_accruals a
                                WHERE a.recommendation_id = u.recommendation_id
                                   OR a.transaction_id = u.transaction_id)
               AND NOT EXISTS (SELECT 1 FROM unpaid_purchases other
                                WHERE other.recommendation_id = u.recommendation_id
                                  AND other.dismissed_at IS NULL))
       WHEN 'dead_letter' THEN EXISTS (
            SELECT 1 FROM dead_letters d
              JOIN dead_letters_closed c
             USING (topic, partition_id, message_offset, message_at)
             WHERE c.outcome = 'dismissed'
               AND partition_id || ':' || message_offset || '@'
                       || (EXTRACT(EPOCH FROM message_at) * 1000)::bigint = r.target)
       ELSE true
       END;
"""


def _actions(allowed: str, suffix: str = "") -> None:
    op.execute("ALTER TABLE operation_requests DROP CONSTRAINT ck_operation_requests_action;")
    op.execute(
        "ALTER TABLE operation_requests ADD CONSTRAINT ck_operation_requests_action "
        f"CHECK (action IN ({allowed})){suffix};"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")
    _actions("'retry', 'close', 'reopen'")
    op.create_index("ix_operation_requests_target", "operation_requests", ["object", "target"])
    op.execute(REOPENABLE_VIEW)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s';")
    op.execute("DROP VIEW operation_requests_reopenable;")
    op.drop_index("ix_operation_requests_target", table_name="operation_requests")
    # Прежние версии такого действия не знают: ждущие завершаются, а журнал
    # остаётся как есть — поэтому NOT VALID.
    op.execute(
        "UPDATE operation_requests SET status = 'FAILED', finished_at = now(), "
        "result = 'не выполнено: система вернулась на прежнюю версию' "
        "WHERE action = 'reopen' AND status = 'PENDING';"
    )
    _actions("'retry', 'close'", " NOT VALID")
