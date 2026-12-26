"""Личные данные: обезличивание по запросу и список клиентов с согласием.

Первая задача ночного запуска, до загрузки покупок:

1. ``erase_due`` исполняет запросы на обезличивание (миграция 031). Запрос ждёт,
   пока клиенту выплатят начисленное и пока его покупки ждут решения на странице
   «Операции». Сначала данные клиента удаляются в ClickHouse, потом — в Postgres:
   если задача упала посередине, запрос остаётся открытым и исполнится в
   следующий раз.
2. ``sync_consents`` переносит в ClickHouse список клиентов с согласием. По нему
   загрузка пропускает чужие покупки, а ``purchases_net`` — только их и отдаёт.
3. Там же удаляются признаки и оценка тех, кто согласие отозвал. Их покупки
   остаются в ``transactions_raw``, но ни в один расчёт не входят; удаляет их
   только обезличивание.
"""

from __future__ import annotations

from typing import Any, Iterator, Sequence

import structlog

from app.rfm_score import libpq_dsn

log = structlog.get_logger("etl.personal_data")

# Все таблицы ClickHouse с номером клиента (полноту держит тест).
CUSTOMER_TABLES = ("consented_users", "transactions_raw", "purchase_refunds", "user_rfm_features")
BUFFER_TABLE = "transactions_buffer"
ROWS_PER_INSERT = 50_000
IDS_PER_DELETE = 1000
WAIT_FOR_MUTATION = {"mutations_sync": 1}

DUE_SQL = """
SELECT request_id, user_id FROM erasure_requests
 WHERE status = 'WAITING' AND cardinality(erasure_waits_for(user_id)) = 0
 ORDER BY requested_at
"""
FORGET_SCORES_SQL = """
UPDATE users u SET rfm_score = NULL
 WHERE u.rfm_score IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM consented_users c WHERE c.user_id = u.user_id)
"""
WITHOUT_CONSENT = "user_id NOT IN (SELECT user_id FROM consented_users)"


def _chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def erase_due(ch: Any, conn: Any) -> int:
    """Исполняет запросы, которым ничего не мешает; возвращает число исполненных."""
    with conn, conn.cursor() as cur:
        cur.execute(DUE_SQL)
        due = cur.fetchall()
    if not due:
        return 0
    # Строка в буфере после удаления вернулась бы в transactions_raw.
    ch.command(f"OPTIMIZE TABLE {BUFFER_TABLE}")
    for part in _chunks([str(user_id) for _request, user_id in due], IDS_PER_DELETE):
        for table in CUSTOMER_TABLES:
            ch.command(
                f"ALTER TABLE {table} DELETE WHERE user_id IN %(ids)s",
                parameters={"ids": tuple(part)},
                settings=WAIT_FOR_MUTATION,
            )
    erased = 0
    for request_id, _user in due:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT anonymise_customer(%s)", (request_id,))
            [[done]] = cur.fetchall()
            # False — за эти секунды клиенту начислили кэшбэк: теперь запрос ждёт выплаты.
            erased += done
    log.info("customers_anonymised", requests=len(due), anonymised=erased)
    return erased


def sync_consents(ch: Any, conn: Any) -> dict[str, int]:
    """Обновляет ``consented_users`` в ClickHouse; прежний список виден до конца."""
    [[sync_id]] = ch.query("SELECT max(sync_id) + 1 FROM consented_users").result_rows
    consented = 0
    with conn, conn.cursor(name="consents") as cur:
        cur.execute("SELECT user_id FROM consented_users")
        while rows := cur.fetchmany(ROWS_PER_INSERT):
            ch.insert(
                "consented_users",
                [(user_id, sync_id) for (user_id,) in rows],
                column_names=["user_id", "sync_id"],
            )
            consented += len(rows)
    ch.command(
        f"ALTER TABLE consented_users DELETE WHERE sync_id < {int(sync_id)}",
        settings=WAIT_FOR_MUTATION,
    )

    [[features]] = ch.query(
        f"SELECT count() FROM user_rfm_features WHERE {WITHOUT_CONSENT}"
    ).result_rows
    if features:
        ch.command(
            f"ALTER TABLE user_rfm_features DELETE WHERE {WITHOUT_CONSENT}",
            settings=WAIT_FOR_MUTATION,
        )
    with conn, conn.cursor() as cur:
        cur.execute(FORGET_SCORES_SQL)
        scores = cur.rowcount
        cur.execute("SELECT count(*) FROM users WHERE anonymised_at IS NULL")
        [[customers]] = cur.fetchall()
    summary = {
        "customers": customers,
        "consented": consented,
        "features_removed": features,
        "scores_removed": scores,
    }
    log.info("consents_synced", **summary)
    return summary


def update(ch: Any, postgres_dsn: str) -> dict[str, int]:
    import psycopg2
    import psycopg2.extras

    conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
    try:
        psycopg2.extras.register_uuid(conn_or_curs=conn)
        erased = erase_due(ch, conn)
        return {"anonymised": erased, **sync_consents(ch, conn)}
    finally:
        conn.close()
