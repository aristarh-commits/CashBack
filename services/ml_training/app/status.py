"""«Модель обучена, вот исход» — отметка в Postgres, по ней работают алерты.

``ModelTrainingOverdue`` следит за временем отметки: ему всё равно, упало обучение
или не запускалось. ``ModelRejected`` — за исходом: модель обучена, но проверка
качества её забраковала. «Не лучше действующей» — обычный исход, а не брак: в
работе остаётся прежняя модель, и она не хуже новой.

Метрики в Pushgateway (``metrics_push``) для этого не годятся: в кластере его
может не быть, а последнее значение он хранит и тогда, когда обучение встало.
"""

from __future__ import annotations

from typing import Any

import structlog

from app.data_loader import libpq_dsn
from app.promote_model import MODEL_NAME, PromotionDecision

log = structlog.get_logger("ml.status")

# Модель не продвинута, но с ней всё в порядке.
NOT_A_REJECTION = ("auc_delta_too_small", "already_production")

TRAINED_SQL = """
INSERT INTO ml_training_status (model, trained_at, outcome, rejected)
VALUES (%s, now(), %s, %s)
ON CONFLICT (model) DO UPDATE
   SET trained_at = now(), outcome = EXCLUDED.outcome, rejected = EXCLUDED.rejected
"""
# Ручной промоушен — не обучение: срок следующего он не сдвигает.
PROMOTED_SQL = """
UPDATE ml_training_status SET outcome = %s, rejected = %s WHERE model = %s
"""


def is_rejection(decision: PromotionDecision) -> bool:
    return not decision.promoted and decision.reason not in NOT_A_REJECTION


def note_training(decision: PromotionDecision, postgres_dsn: str) -> bool:
    """Обучение закончено с этим исходом."""
    return _write(postgres_dsn, TRAINED_SQL, (MODEL_NAME, decision.reason, is_rejection(decision)))


def note_manual_promotion(decision: PromotionDecision, postgres_dsn: str) -> bool:
    """Оператор продвинул модель сам: брак разобран."""
    return _write(postgres_dsn, PROMOTED_SQL, (decision.reason, is_rejection(decision), MODEL_NAME))


def _write(postgres_dsn: str, sql: str, params: tuple[Any, ...]) -> bool:
    """Сбой записи не роняет обучение: Job повторил бы его целиком ради одной
    строки. Отметка останется старой, и алерт об этом сообщит."""
    import psycopg2

    try:
        conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(sql, params)
        finally:
            conn.close()
    except psycopg2.Error as exc:
        log.error("training_status_not_saved", error=str(exc).strip())
        return False
    return True
