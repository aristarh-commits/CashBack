"""Отметки «этап ночного запуска удался» — по ним алерт видит, что его не было.

Отметку ставит сам этап, последним действием. Поэтому алерту (``EtlStageOverdue``)
всё равно, что случилось: этап упал, до него не дошла очередь или Airflow стоит.

* ``personal_data`` — обезличивание по запросам и список клиентов с согласием;
* ``load`` — покупки в ClickHouse, offset'ы зафиксированы;
* ``features`` — RFM-признаки и ``users.rfm_score``;
* ``popularity`` — порядок категорий для новых клиентов;
* ``effect`` — сколько покупок добавили кампании;
* ``reconcile`` — ночная сверка;
* ``quarantine`` — число отложенных записей для алерта;
* ``cleanup`` — старые файлы staging;
* ``history`` — старые запуски и журналы самого Airflow.
"""

from __future__ import annotations

from app.rfm_score import libpq_dsn

# Строки таблицы создают миграции 018, 026–028, 031: новому этапу нужна новая миграция.
STAGES = (
    "personal_data",
    "load",
    "features",
    "popularity",
    "effect",
    "reconcile",
    "quarantine",
    "cleanup",
    "history",
)

SUCCEEDED_SQL = """
INSERT INTO etl_stage_success (stage) VALUES (%s)
ON CONFLICT (stage) DO UPDATE SET succeeded_at = now()
"""


def succeeded(stage: str, postgres_dsn: str) -> None:
    import psycopg2

    if stage not in STAGES:
        raise ValueError(f"unknown ETL stage {stage!r}")
    conn = psycopg2.connect(libpq_dsn(postgres_dsn), connect_timeout=10)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(SUCCEEDED_SQL, (stage,))
    finally:
        conn.close()
