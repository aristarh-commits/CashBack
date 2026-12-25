"""Жизненный цикл офферов: sweep истёкших рекомендаций (stage E — B52).

Раньше здесь жил планировщик SNOOZE: на каждый «отложить» — задача
APScheduler в памяти процесса, которая через ``snooze_days`` возвращала
строку в PENDING. Рестарт или другая реплика теряли задачу, а строку в
PENDING никто не выдавал. Теперь срок SNOOZE — колонка
``recommendations.snoozed_until`` (миграция 011): её пишет сам отклик, а
выдача (``GET /v1/mobile/recommendations``) показывает оффер снова, когда
срок прошёл. Состояние — в БД, никаких задач в памяти.

Здесь осталась одна периодическая задача: открытые офферы (PENDING или
SNOOZE) с истёкшим ``expires_at`` → EXPIRED. Отклик на такой оффер и так
получает 410 (условие ``expires_at > now()`` в UPDATE), sweep делает это
видимым в данных: воронка и онлайн-CTR отличают «не ответил» от «ещё
думает». Батчи с ``SKIP LOCKED``: реплики не ждут друг друга, повторный
прогон идемпотентен.

Каждый успех двигает ``scheduler_job_last_success_timestamp_seconds{task}``.
Метрики — те же, что у планировщика campaign_manager, поэтому и алерт общий:
``SchedulerJobOverdue`` сработает, если задача падает, зависла или планировщик
не запустился.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from prometheus_client import Counter, Gauge
from sqlalchemy import text

log = structlog.get_logger("mobile.scheduling")

EXPIRE_BATCH = 5000
TASK = "expire-offers"

OFFERS_EXPIRED = Counter(
    "mobile_offers_expired",
    "Recommendations moved to EXPIRED by the sweep",
)
SWEEP_FAILURES = Counter(
    "mobile_offer_sweep_failures",
    "Failed runs of the offer expiry sweep",
)

SCHEDULER_JOB_SUCCESS = Gauge(
    "scheduler_job_last_success_timestamp_seconds",
    "When the mobile_api scheduler job last succeeded",
    ["task"],
)
SCHEDULER_JOB_INTERVAL = Gauge(
    "scheduler_job_interval_seconds",
    "How often the mobile_api scheduler job runs",
    ["task"],
)

EXPIRE_OFFERS_SQL = text(
    """
    WITH due AS (
        SELECT recommendation_id
          FROM recommendations
         WHERE response_status IN ('PENDING', 'SNOOZE')
           AND expires_at <= now()
         ORDER BY expires_at
         LIMIT :batch
           FOR UPDATE SKIP LOCKED
    )
    UPDATE recommendations r
       SET response_status = 'EXPIRED',
           snoozed_until   = NULL
      FROM due
     WHERE r.recommendation_id = due.recommendation_id
    RETURNING r.recommendation_id
    """
)


async def expire_offers(db_engine: Any, *, batch: int = EXPIRE_BATCH) -> int:
    """PENDING/SNOOZE с истёкшим сроком → EXPIRED; число переведённых строк.

    Каждый батч — своя транзакция: длинный хвост не держит блокировки."""
    total = 0
    while True:
        async with db_engine.begin() as conn:
            rows = (await conn.execute(EXPIRE_OFFERS_SQL, {"batch": batch})).fetchall()
        total += len(rows)
        if len(rows) < batch:
            break
    if total:
        OFFERS_EXPIRED.inc(total)
        log.info("offers_expired", count=total)
    return total


async def run_expiry_sweep(db_engine: Any) -> None:
    """Один прогон; сбой — в лог и в счётчик, планировщик живёт дальше."""
    try:
        await expire_offers(db_engine)
    except Exception as exc:  # noqa: BLE001
        SWEEP_FAILURES.inc()
        log.warning("offer_sweep_failed", error=f"{type(exc).__name__}: {exc}")
    else:
        SCHEDULER_JOB_SUCCESS.labels(task=TASK).set_to_current_time()


class OfferExpirySweeper:
    def __init__(self, db_engine: Any, *, interval_seconds: int) -> None:
        self._db = db_engine
        self._interval = interval_seconds
        self._scheduler: AsyncIOScheduler | None = None
        # До первого успеха — время старта сервиса.
        SCHEDULER_JOB_INTERVAL.labels(task=TASK).set(interval_seconds)
        SCHEDULER_JOB_SUCCESS.labels(task=TASK).set_to_current_time()

    def start(self) -> None:
        sched = AsyncIOScheduler(timezone="UTC")
        sched.add_job(
            run_expiry_sweep,
            "interval",
            args=(self._db,),
            id=TASK,
            seconds=self._interval,
            next_run_time=datetime.now(UTC),
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        sched.start()
        self._scheduler = sched
        log.info("offer_sweep_started", interval_seconds=self._interval)

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
