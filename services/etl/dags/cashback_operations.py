"""DAG that does what administrators ask for on the page "Операции".

The quarantine files of the ETL are on its own volume, so campaign_manager can
only leave a request in Postgres (``operation_requests``); this DAG executes the
pending ones every five minutes. See ``app/operations.py``.

A request that is not executed stays pending on the page; after half an hour the
alert ``OperationRequestStuck`` fires.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from airflow.decorators import dag, task

log = logging.getLogger("cashback_operations")


@dag(
    dag_id="cashback_operations",
    description="Requests of the admin panel about the ETL quarantine",
    schedule="*/5 * * * *",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    is_paused_upon_creation=False,
    default_args={
        "owner": "cashback-team",
        "depends_on_past": False,
        "email_on_failure": False,
        # The next run is the retry.
        "retries": 0,
        "execution_timeout": timedelta(minutes=30),
    },
    tags=["cashback", "etl"],
)
def cashback_operations() -> None:
    @task
    def execute_requests() -> dict:
        from app import operations
        from app.settings import get_settings

        summary = operations.execute(get_settings())
        log.info("operations=%s", summary)
        return summary

    execute_requests()


cashback_operations()
