"""Background scheduler — independent housekeeping jobs.

* ``complete-expired-campaigns`` — ACTIVE/PAUSED campaigns past ``end_date``
  become COMPLETED (compare-and-set in the UPDATE itself, B38);
* ``export-budget-metrics`` / ``export-online-ctr`` — Prometheus gauges;
* ``export-unpaid-purchases`` — open findings of the nightly reconciliation
  (``unpaid_purchases_open``, written by the ETL's ``find_unpaid_purchases``);
* ``export-etl-quarantine`` — records the ETL set aside and nobody dealt with
  yet (``etl_quarantine_open``, written by the ETL);
* ``export-operation-requests`` — how long the oldest request of the page
  «Операции» has been waiting for its executor;
* ``export-etl-stages`` — when every stage of the nightly ETL last succeeded
  (``etl_stage_success``, written by the ETL);
* ``export-ml-training`` — when the ranking model was last trained and whether the
  gates rejected it (``ml_training_status``, written by ml_training);
* ``export-postgres-backup`` — the moment of the last verified backup
  (``postgres_backup``, written by the chart's backup job);
* ``check-budget-ledger`` — ``budget_spent`` against the sum of the campaign's
  accruals, hourly: it reads the whole ledger;
* ``pay-due-cashback`` — on the 1st, accruals for the purchases of the past
  months become PAID; checked hourly, so that late ones do not wait for the
  next 1st. Only the status changes: no money is transferred here;
* ``republish-ml-limits`` — the ML-limits snapshot for BRE rule R7, every
  ``ML_LIMITS_REPUBLISH_SECONDS`` (B39: a failed publish after
  ``PUT /ml-limits`` is retried here, whatever the other jobs do).

Each job runs in its own try: one failing job neither stops the others nor
the scheduler, and every failure increments
``scheduler_job_failures_total{task}``. Every success moves
``scheduler_job_last_success_timestamp_seconds{task}``: it goes stale when the
job fails, hangs or the scheduler never started (alert ``SchedulerJobOverdue``).
Unless stated otherwise they run every ``SCHEDULING_INTERVAL_MINUTES``
(default 15).

There is no daily-limit pause any more (B22): ``daily_limit`` is enforced by
``eligible_campaigns`` and the accrual transaction — the campaign stops
paying for the rest of the Moscow day, its status does not change, so nothing
has to resume it the next day.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from prometheus_client import Counter, Gauge
from sqlalchemy import text

log = structlog.get_logger("scheduling")

ML_LIMITS_REPUBLISH_SECONDS = 60
LEDGER_CHECK_HOURS = 1
PAYOUT_HOURS = 1
# Начислений за одну транзакцию: первый прогон на старой базе — весь журнал.
PAYOUT_BATCH = 5000

# Сбои фоновых задач по имени задачи (B39: раньше сбой любой задачи молча
# обрывал весь тик, в том числе переиздание снапшота ML-лимитов).
# Метка — task, а не job: job Prometheus ставит сам (имя сервиса), а такую же
# метку метрики переименовывает в exported_job, и алерт её не находит.
SCHEDULER_JOB_FAILURES = Counter(
    "scheduler_job_failures",
    "Failed runs of campaign_manager scheduler jobs",
    ["task"],
)
# Стареет, если задача падает, зависла или планировщик не запустился. До первого
# успеха — время старта сервиса.
SCHEDULER_JOB_SUCCESS = Gauge(
    "scheduler_job_last_success_timestamp_seconds",
    "When the campaign_manager scheduler job last succeeded",
    ["task"],
)
# Чтобы порог алерта следовал за расписанием (SCHEDULING_INTERVAL_MINUTES).
SCHEDULER_JOB_INTERVAL = Gauge(
    "scheduler_job_interval_seconds",
    "How often the campaign_manager scheduler job runs",
    ["task"],
)

# Exported for Prometheus alerting (CampaignBudgetNearlyExhausted):
# ratio 0..1 per ACTIVE campaign, refreshed every scheduler tick.
BUDGET_UTILIZATION = Gauge(
    "campaign_budget_utilization_ratio",
    "budget_spent / budget_total for ACTIVE campaigns",
    ["campaign_id", "name"],
)

# Онлайн-качество продовой модели (фаза 18): доля принятых среди
# отреагировавших за последние 7 дней, по версии модели из MLflow.
# Версия пишется в recommendations.model_version (миграция 005).
# «Отреагировал» — ACCEPTED / DECLINED / SNOOZE: EXPIRED (sweep mobile_api,
# B52) — оффер без отклика, в знаменатель не идёт (как «opened» воронки).
ML_ONLINE_CTR = Gauge(
    "ml_online_ctr",
    "accepted / responded recommendations over the last 7 days",
    ["model_version"],
)

# Ночная сверка: покупки, по которым кэшбэк положен, а начисления нет.
UNPAID_PURCHASES = Gauge(
    "unpaid_purchases_open",
    "Purchases that should have earned cashback but have no accrual (nightly reconciliation)",
)
# Отложенное ETL: чего нет в аналитике, признаках модели и ночной сверке.
ETL_QUARANTINE = Gauge(
    "etl_quarantine_open",
    "Records the ETL could not load and nobody has dealt with yet",
    ["kind"],
)
# Ночной запуск ETL: отметка стареет, если этап упал или запуска не было.
ETL_STAGE_SUCCESS = Gauge(
    "etl_stage_last_success_timestamp_seconds",
    "When the stage of the nightly ETL last succeeded",
    ["stage"],
)
# Еженедельное обучение модели: отметка стареет, если оно упало или его не было.
ML_TRAINED = Gauge(
    "ml_training_last_timestamp_seconds",
    "When the ranking model was last trained",
)
# Серия есть, только пока забракован последний кандидат.
ML_REJECTED = Gauge(
    "ml_training_rejected",
    "1 while the last trained model is rejected by the promotion gates",
    ["reason"],
)
# Резервная копия Postgres: отметка стареет, если копия не сделана или не прошла
# проверку восстановлением. NaN — копии не включены: алерт на нём молчит.
POSTGRES_BACKUP = Gauge(
    "postgres_backup_last_success_timestamp_seconds",
    "Moment of the last verified backup; of the first attempt until one succeeds",
)
POSTGRES_BACKUP.set(math.nan)
# Действия со страницы «Операции»: растёт, если исполнитель стоит.
OPERATION_REQUEST_AGE = Gauge(
    "operation_requests_oldest_pending_age_seconds",
    "Age of the oldest admin request that nobody has executed yet, 0 if none",
    ["object"],
)
# Только разошедшиеся кампании: нет серий — журнал и бюджеты сходятся.
LEDGER_DRIFT = Gauge(
    "campaign_ledger_drift_rub",
    "budget_spent minus the sum of the campaign's accruals, mismatched campaigns only",
    ["campaign_id", "name"],
)


# Compare-and-set: условие на статус — в самом UPDATE, под блокировкой строки;
# кампания, которую тем временем поставили на паузу или завершили через API,
# получает переход только из того статуса, в котором она сейчас (B38).
# end_date <= now(): кампания перестаёт быть положенной ровно в end_date
# (eligible_campaigns: p_at < end_date) — тогда же её и завершаем. Архивную
# не трогаем: статус архивной кампании не меняется (как и через API).
COMPLETE_EXPIRED_SQL = text(
    """
    UPDATE cashback_campaigns
       SET status = 'COMPLETED'
     WHERE status IN ('ACTIVE', 'PAUSED')
       AND archived_at IS NULL
       AND end_date <= now()
    RETURNING campaign_id
    """
)


# A/B-эксперимент со сроком: выдача перестаёт учитывать его сама, здесь — статус.
STOP_FINISHED_EXPERIMENTS_SQL = text(
    """
    UPDATE ab_experiments
       SET status = 'STOPPED'
     WHERE status = 'ACTIVE'
       AND end_date <= now()
    RETURNING experiment_id
    """
)


# Кэшбэк выплачивают 1-го числа месяца, следующего за месяцем покупки:
# созрело всё, что куплено до начала текущего месяца (:month_start). Время
# покупки неизвестно только у начислений до миграции 015 — берём время
# начисления. SKIP LOCKED: строку, которую сейчас уменьшает возврат, выплатит
# следующий запуск. Статус кампании, согласие и бюджет не проверяются — они решали,
# начислять ли; начисленное уже должны. Полностью возвращённая покупка (кэшбэк
# стал 0) остаётся PENDING: выплачивать по ней нечего.
#
# Покупку могли вернуть после выплаты (миграция 021): переплаченное — долг
# клиента, сумма paid_amount - cashback_amount по его выплатам. Он удерживается
# из следующих выплат: held — сколько из этой, paid_amount — сколько осталось.
PAY_DUE_SQL = text(
    """
    WITH due AS MATERIALIZED (
        SELECT accrual_id, user_id, cashback_amount
          FROM cashback_accruals
         WHERE status = 'PENDING'
           AND cashback_amount > 0
           AND COALESCE(transaction_at, accrued_at) < :month_start
         ORDER BY accrued_at
         LIMIT :batch
           FOR UPDATE SKIP LOCKED
    ), debt AS (
        SELECT user_id, sum(paid_amount - cashback_amount) AS owed
          FROM cashback_accruals
         WHERE paid_amount IS NOT NULL
           AND user_id IN (SELECT user_id FROM due)
         GROUP BY user_id
    ), split AS (
        SELECT due.accrual_id,
               GREATEST(0, LEAST(
                   due.cashback_amount,
                   COALESCE(debt.owed, 0) - COALESCE(sum(due.cashback_amount) OVER (
                       PARTITION BY due.user_id ORDER BY due.accrual_id
                       ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0)
               )) AS held
          FROM due
          LEFT JOIN debt USING (user_id)
    ), paid AS (
        UPDATE cashback_accruals a
           SET status = 'PAID', paid_at = now(),
               paid_amount = CASE WHEN split.held > 0
                                  THEN a.cashback_amount - split.held END
          FROM split
         WHERE a.accrual_id = split.accrual_id
        RETURNING a.cashback_amount - split.held AS amount, split.held
    )
    SELECT count(*) AS n, COALESCE(sum(amount), 0) AS amount,
           COALESCE(sum(held), 0) AS held
      FROM paid
    """
)
# Выплачивает одна реплика за раз: двое посчитали бы один и тот же долг и
# удержали его дважды.
PAYOUT_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtextextended('pay-due-cashback', 0))")


BUDGET_EXPORT_SQL = text(
    """
    SELECT campaign_id::text AS campaign_id,
           name,
           budget_total,
           budget_spent
      FROM cashback_campaigns
     WHERE status = 'ACTIVE'
    """
)


async def export_budget_metrics(db_engine: Any) -> int:
    """Refresh the budget-utilization gauge for all ACTIVE campaigns.

    Labels are cleared first so campaigns that finished (or were paused)
    disappear from the exposition instead of freezing at the last value.
    """
    async with db_engine.connect() as conn:
        rows = (await conn.execute(BUDGET_EXPORT_SQL)).fetchall()

    BUDGET_UTILIZATION.clear()
    for row in rows:
        total = float(row.budget_total or 0)
        ratio = float(row.budget_spent or 0) / total if total > 0 else 0.0
        BUDGET_UTILIZATION.labels(
            campaign_id=row.campaign_id,
            name=row.name,
        ).set(round(ratio, 4))
    return len(rows)


_ONLINE_CTR_SQL = text(
    """
    SELECT model_version,
           count(*) FILTER (WHERE response_status = 'ACCEPTED')::float
             / NULLIF(count(*) FILTER (
                   WHERE response_status IN ('ACCEPTED', 'DECLINED', 'SNOOZE')), 0)
             AS ctr
      FROM recommendations
     WHERE generated_at >= now() - interval '7 days'
       AND model_version IS NOT NULL
     GROUP BY model_version
    """
)


async def export_online_ctr(db_engine: Any) -> int:
    """Онлайн-CTR по версиям модели за 7 дней → gauge ml_online_ctr."""
    async with db_engine.connect() as conn:
        rows = (await conn.execute(_ONLINE_CTR_SQL)).fetchall()
    ML_ONLINE_CTR.clear()
    n = 0
    for row in rows:
        if row.ctr is None:
            continue
        ML_ONLINE_CTR.labels(model_version=str(row.model_version)).set(round(float(row.ctr), 6))
        n += 1
    return n


async def export_unpaid_purchases(db_engine: Any) -> int:
    async with db_engine.connect() as conn:
        n = (await conn.execute(text("SELECT count(*) FROM unpaid_purchases_open"))).scalar_one()
    UNPAID_PURCHASES.set(n)
    return n


async def export_etl_quarantine(db_engine: Any) -> int:
    async with db_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT kind, entries FROM etl_quarantine_open"))).all()
    for row in rows:
        ETL_QUARANTINE.labels(kind=row.kind).set(row.entries)
    return sum(row.entries for row in rows)


async def export_etl_stages(db_engine: Any) -> int:
    async with db_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT stage, succeeded_at FROM etl_stage_success"))).all()
    for row in rows:
        ETL_STAGE_SUCCESS.labels(stage=row.stage).set(row.succeeded_at.timestamp())
    return len(rows)


async def export_postgres_backup(db_engine: Any) -> int:
    async with db_engine.connect() as conn:
        at = (
            await conn.execute(
                text("SELECT COALESCE(succeeded_at, first_attempt_at) FROM postgres_backup")
            )
        ).scalar()
    POSTGRES_BACKUP.set(math.nan if at is None else at.timestamp())
    return int(at is not None)


_OPERATION_REQUEST_AGE_SQL = text(
    """
    SELECT o.object, COALESCE(EXTRACT(EPOCH FROM now() - min(r.requested_at)), 0) AS age
      FROM (VALUES ('unpaid'), ('dead_letter'), ('quarantine')) AS o (object)
      LEFT JOIN operation_requests r ON r.object = o.object AND r.status = 'PENDING'
     GROUP BY o.object
    """
)


async def export_operation_requests(db_engine: Any) -> int:
    """Возраст самого старого ждущего действия → gauge; сколько видов ждёт."""
    async with db_engine.connect() as conn:
        rows = (await conn.execute(_OPERATION_REQUEST_AGE_SQL)).all()
    for row in rows:
        OPERATION_REQUEST_AGE.labels(object=row.object).set(float(row.age))
    return sum(row.age > 0 for row in rows)


async def export_ml_training(db_engine: Any) -> int:
    async with db_engine.connect() as conn:
        rows = (
            await conn.execute(text("SELECT trained_at, outcome, rejected FROM ml_training_status"))
        ).all()
    ML_REJECTED.clear()
    for row in rows:
        ML_TRAINED.set(row.trained_at.timestamp())
        if row.rejected:
            ML_REJECTED.labels(reason=row.outcome).set(1)
    return len(rows)


# Один запрос — один снимок: начисление и budget_spent меняются одной
# транзакцией, поэтому начисления «в полёте» расхождения не дают.
LEDGER_DRIFT_SQL = text(
    """
    SELECT c.campaign_id::text AS campaign_id, c.name,
           c.budget_spent - COALESCE(a.accrued, 0) AS drift
      FROM cashback_campaigns c
      LEFT JOIN (SELECT campaign_id, sum(cashback_amount) AS accrued
                   FROM cashback_accruals
                  GROUP BY campaign_id) a USING (campaign_id)
     WHERE c.budget_spent <> COALESCE(a.accrued, 0)
     ORDER BY c.campaign_id
    """
)


async def check_budget_ledger(db_engine: Any) -> int:
    """Сверить ``budget_spent`` с журналом начислений; число расхождений."""
    async with db_engine.connect() as conn:
        rows = (await conn.execute(LEDGER_DRIFT_SQL)).fetchall()
    LEDGER_DRIFT.clear()
    for row in rows:
        LEDGER_DRIFT.labels(campaign_id=row.campaign_id, name=row.name).set(float(row.drift))
        log.error("budget_ledger_mismatch", campaign_id=row.campaign_id, drift=str(row.drift))
    return len(rows)


async def republish_ml_limits_snapshot(db_engine: Any, redis_client: Any) -> None:
    """Переиздать снапшот ml_limits в Redis: самовосстановление после
    рестарта Redis и после ``PUT /ml-limits``, ответившего 503 (B39)."""
    if redis_client is None:
        return
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.api.ml_limits import publish_snapshot

    async with AsyncSession(db_engine, expire_on_commit=False) as session:
        await publish_snapshot(redis_client, session)


async def complete_expired_campaigns(db_engine: Any) -> int:
    async with db_engine.begin() as conn:
        result = await conn.execute(COMPLETE_EXPIRED_SQL)
        rows = result.fetchall()
    if rows:
        log.info("auto_completed_campaigns", count=len(rows))
    return len(rows)


async def stop_finished_experiments(db_engine: Any) -> int:
    async with db_engine.begin() as conn:
        rows = (await conn.execute(STOP_FINISHED_EXPERIMENTS_SQL)).fetchall()
    if rows:
        log.info("auto_stopped_experiments", count=len(rows))
    return len(rows)


def month_start(now: datetime, tz: tzinfo) -> datetime:
    return now.astimezone(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


async def pay_due_cashback(
    db_engine: Any, *, tz: tzinfo, now: datetime | None = None, batch: int = PAYOUT_BATCH
) -> tuple[int, Decimal]:
    """Кэшбэк за покупки прошлых месяцев → PAID, пачками; (сколько, сумма).

    Сумма — к выплате, без удержанного за возвращённые покупки.

    Сбой посреди журнала не отменяет уже выплаченные пачки, остальное возьмёт
    следующий прогон.
    """
    due_before = month_start(now or datetime.now(UTC), tz)
    total, amount, held = 0, Decimal("0"), Decimal("0")
    while True:
        async with db_engine.begin() as conn:
            await conn.execute(PAYOUT_LOCK_SQL)
            row = (
                await conn.execute(PAY_DUE_SQL, {"month_start": due_before, "batch": batch})
            ).one()
        total += row.n
        amount += row.amount
        held += row.held
        if row.n < batch:
            break
    if total:
        log.info(
            "cashback_paid",
            accruals=total,
            amount=str(amount),
            held_for_refunds=str(held),
            purchased_before=due_before.isoformat(),
        )
    return total, amount


async def run_job(name: str, job: Callable[[], Awaitable[Any]]) -> None:
    """Выполнить одну задачу; сбой — в лог и в счётчик, но не дальше."""
    try:
        await job()
    except Exception as exc:  # noqa: BLE001
        SCHEDULER_JOB_FAILURES.labels(task=name).inc()
        log.warning("scheduler_job_failed", job=name, error=str(exc))
    else:
        SCHEDULER_JOB_SUCCESS.labels(task=name).set_to_current_time()


# ---------------------------------------------------------------------------
class CampaignScheduler:
    def __init__(
        self,
        db_engine: Any,
        *,
        redis_client: Any = None,
        interval_minutes: int = 15,
        payout_timezone: str = "Europe/Moscow",
        republish_seconds: int = ML_LIMITS_REPUBLISH_SECONDS,
    ) -> None:
        self._db = db_engine
        self._redis = redis_client
        self._interval = interval_minutes
        self._payout_tz = ZoneInfo(payout_timezone)
        self._republish = republish_seconds
        self._scheduler: AsyncIOScheduler | None = None
        # Здесь, а не в start(): незапустившийся планировщик тоже должен быть виден.
        for name, _, every in self.jobs():
            SCHEDULER_JOB_FAILURES.labels(task=name)
            SCHEDULER_JOB_INTERVAL.labels(task=name).set(timedelta(**every).total_seconds())
            SCHEDULER_JOB_SUCCESS.labels(task=name).set_to_current_time()

    def jobs(self) -> list[tuple[str, Callable[[], Awaitable[Any]], dict[str, int]]]:
        """(имя, задача, интервал) — каждая задача планируется отдельно."""
        every = {"minutes": self._interval}
        return [
            ("complete-expired-campaigns", lambda: complete_expired_campaigns(self._db), every),
            ("stop-finished-experiments", lambda: stop_finished_experiments(self._db), every),
            ("export-budget-metrics", lambda: export_budget_metrics(self._db), every),
            ("export-online-ctr", lambda: export_online_ctr(self._db), every),
            ("export-unpaid-purchases", lambda: export_unpaid_purchases(self._db), every),
            ("export-etl-quarantine", lambda: export_etl_quarantine(self._db), every),
            ("export-etl-stages", lambda: export_etl_stages(self._db), every),
            ("export-postgres-backup", lambda: export_postgres_backup(self._db), every),
            ("export-ml-training", lambda: export_ml_training(self._db), every),
            ("export-operation-requests", lambda: export_operation_requests(self._db), every),
            (
                "check-budget-ledger",
                lambda: check_budget_ledger(self._db),
                {"hours": LEDGER_CHECK_HOURS},
            ),
            (
                "pay-due-cashback",
                lambda: pay_due_cashback(self._db, tz=self._payout_tz),
                {"hours": PAYOUT_HOURS},
            ),
            (
                "republish-ml-limits",
                lambda: republish_ml_limits_snapshot(self._db, self._redis),
                {"seconds": self._republish},
            ),
        ]

    def start(self) -> None:
        scheduler = AsyncIOScheduler(timezone="UTC")
        now = datetime.now(UTC)  # первый прогон каждой задачи — сразу
        for name, job, every in self.jobs():
            scheduler.add_job(
                run_job,
                "interval",
                args=(name, job),
                id=name,
                replace_existing=True,
                next_run_time=now,
                max_instances=1,
                coalesce=True,
                **every,
            )
        scheduler.start()
        self._scheduler = scheduler
        log.info(
            "scheduler_started", interval_minutes=self._interval, republish_seconds=self._republish
        )

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
