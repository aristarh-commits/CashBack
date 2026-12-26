"""Возвраты покупок: Postgres → ClickHouse, для признаков клиентов.

Возвраты принимает ``transaction_listener`` и пишет в ``purchase_refunds``
(миграция 021). RFM-признаки считает ClickHouse по представлению
``purchases_net`` — покупки за вычетом возвращённого; здесь ему привозят
возвраты.
"""

from __future__ import annotations

from typing import Any

import structlog

from app.rfm_score import libpq_dsn

log = structlog.get_logger("etl.refunds")

COLUMNS = ("refund_id", "transaction_id", "user_id", "amount", "recorded_at")
ROWS_PER_INSERT = 10_000

# recorded_at — начало транзакции listener'а, а видна строка после COMMIT:
# возврат, записанный «раньше» уже загруженного, мог появиться позже него.
OVERLAP_SECONDS = 24 * 3600

# Только тех, чьи покупки могли попасть в ClickHouse. Согласие сейчас отозвано —
# возврат всё равно нужен: клиент может его вернуть, а покупки уже загружены.
NEW_REFUNDS_SQL = f"""
SELECT {', '.join(f"r.{column}" for column in COLUMNS)}
  FROM purchase_refunds r
  JOIN users u USING (user_id)
 WHERE r.recorded_at >= to_timestamp(%s)
   AND u.anonymised_at IS NULL
   AND EXISTS (SELECT 1 FROM user_consents c
                WHERE c.user_id = r.user_id
                  AND c.consent_type = 'personalised_cashback' AND c.status = 'GRANTED')
"""
LOADED_UP_TO_SQL = "SELECT toUnixTimestamp(max(recorded_at)) FROM purchase_refunds"


def load_refunds(ch: Any, postgres_dsn: str) -> int:
    """Дозагружает возвраты, записанные после прошлой загрузки; возвращает их число.

    Повторы (сутки перекрытия, перезапуск задачи) безвредны: в ClickHouse строка
    с тем же ``refund_id`` остаётся одна."""
    import psycopg2
    import psycopg2.extras

    # Число секунд, а не дата: у неё был бы пояс клиента ClickHouse. Пустая
    # таблица — 1970 год: первая загрузка берёт все возвраты.
    [[loaded_up_to]] = ch.query(LOADED_UP_TO_SQL).result_rows
    loaded = 0
    conn = psycopg2.connect(libpq_dsn(postgres_dsn))
    try:
        psycopg2.extras.register_uuid(conn_or_curs=conn)
        # Именованный курсор: первая загрузка не держит в памяти всю таблицу.
        with conn, conn.cursor(name="refunds") as cur:
            cur.execute(NEW_REFUNDS_SQL, (loaded_up_to - OVERLAP_SECONDS,))
            while rows := cur.fetchmany(ROWS_PER_INSERT):
                ch.insert("purchase_refunds", rows, column_names=list(COLUMNS))
                loaded += len(rows)
    finally:
        conn.close()
    log.info("refunds_loaded", refunds=loaded)
    return loaded
