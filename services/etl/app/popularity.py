"""Популярность категорий — порядок предложений для новых клиентов.

Считаются клиенты, а не покупки: иначе категорию, где покупают по три раза в день
(фастфуд), один и тот же человек поднял бы выше той, где бывают все. Возвращённая
целиком покупка не в счёт.

Пишутся все категории как есть. Какие из них можно предлагать, решает
recommendation_api: он только упорядочивает по этим числам свой список.
"""

from __future__ import annotations

from typing import Any

import structlog

from app.rfm_score import libpq_dsn

log = structlog.get_logger("etl.popularity")

BUYERS_SQL = """
SELECT toString(mcc_code) AS mcc, uniqExact(user_id) AS buyers
FROM purchases_net
WHERE amount > 0 AND transaction_date >= now() - INTERVAL {window_days} DAY
GROUP BY mcc
ORDER BY buyers DESC, mcc
""".strip()


def update(ch: Any, postgres_dsn: str, *, window_days: int) -> int:
    """Заменяет ``category_popularity`` целиком; возвращает число категорий.

    Покупок в окне нет — таблица пустая, и порядок снова берётся из кода."""
    import psycopg2
    from psycopg2.extras import execute_values

    rows = [
        (mcc, int(buyers))
        for mcc, buyers in ch.query(BUYERS_SQL.format(window_days=int(window_days))).result_rows
    ]
    conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
    try:
        # Одной транзакцией: читатель видит либо вчерашние числа, либо новые.
        with conn, conn.cursor() as cur:
            cur.execute("DELETE FROM category_popularity")
            if rows:
                execute_values(
                    cur, "INSERT INTO category_popularity (mcc_code, buyers) VALUES %s", rows
                )
    finally:
        conn.close()
    log.info("category_popularity_updated", categories=len(rows), top=[mcc for mcc, _ in rows[:5]])
    return len(rows)
