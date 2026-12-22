"""``users.rfm_score`` — RFM-квинтиль клиента (B26, миграция 009).

``eligible_campaigns`` сверяет с ним фильтр ``rfm_min`` / ``rfm_max`` кампании,
``NULL`` — «неизвестен»: такая кампания клиенту не положена. До этапа F оценку
писал только демо-сидер, и вне демо кампании с RFM-фильтром не платили никому.
Правило то же, что в ``scripts/seed_demo_data.py`` (паритет держит тест).
"""

from __future__ import annotations

from typing import Any

import structlog

log = structlog.get_logger("etl.rfm_score")

RFM_LEVELS = 5

FEATURES_SQL = (
    "SELECT toString(user_id), recency_days, frequency_total, monetary_total "
    "FROM user_rfm_features FINAL"
)
UPDATE_SQL = (
    "UPDATE users u SET rfm_score = v.score "
    "FROM (VALUES %s) AS v(user_id, score) "
    "WHERE u.user_id = v.user_id AND u.rfm_score IS DISTINCT FROM v.score"
)


def _quintiles(values: dict[str, Any]) -> dict[str, int]:
    """Квинтиль 1…5 (5 — у наибольших) по перцентилю ``(среднее место + 0.5) / n``.

    Равные значения попадают в один квинтиль, одинаковые у всех — в средний."""
    first: dict[Any, int] = {}
    last: dict[Any, int] = {}
    for i, value in enumerate(sorted(values.values())):
        first.setdefault(value, i)
        last[value] = i
    n = len(values)
    return {key: (first[v] + last[v] + 1) * RFM_LEVELS // (2 * n) + 1 for key, v in values.items()}


def rfm_scores(rows: list[tuple[str, int, int, Any]]) -> dict[str, int]:
    """``[(user_id, recency_days, frequency_total, monetary_total)]`` → оценки 1…5.

    R (меньше дней — лучше), F и M — квинтили среди всех клиентов с признаками,
    итог — квинтиль суммы R + F + M; 5 — лучший клиент."""
    recency = _quintiles({uid: -days for uid, days, _f, _m in rows})
    frequency = _quintiles({uid: freq for uid, _r, freq, _m in rows})
    monetary = _quintiles({uid: money for uid, _r, _f, money in rows})
    return _quintiles({uid: recency[uid] + frequency[uid] + monetary[uid] for uid, *_ in rows})


def libpq_dsn(dsn: str) -> str:
    """DSN сервисов (``postgresql+asyncpg://``) → DSN для psycopg2."""
    scheme, sep, rest = dsn.partition("://")
    return f"{scheme.partition('+')[0]}{sep}{rest}"


def update_users(ch: Any, postgres_dsn: str) -> int:
    """Пересчитывает оценки по ``user_rfm_features``; возвращает число изменённых.

    Клиентов без строки признаков не трогает: их оценка остаётся прежней."""
    import psycopg2
    from psycopg2.extras import execute_values

    scores = rfm_scores([tuple(row) for row in ch.query(FEATURES_SQL).result_rows])
    if not scores:
        log.info("rfm_scores_no_features")
        return 0
    changed = 0
    pairs = sorted(scores.items())  # один порядок блокировок строк
    conn = psycopg2.connect(libpq_dsn(postgres_dsn))
    try:
        with conn, conn.cursor() as cur:
            for i in range(0, len(pairs), 1000):
                execute_values(
                    cur,
                    UPDATE_SQL,
                    pairs[i : i + 1000],
                    template="(%s::uuid, %s::smallint)",
                    page_size=1000,
                )
                changed += cur.rowcount
    finally:
        conn.close()
    log.info("rfm_scores_updated", users=len(scores), changed=changed)
    return changed
