"""Планировщик: независимые задачи и счётчик их сбоев (этап C — B39, B22).

Раньше всё шло одним тиком в общем try: сбой ``complete_expired`` или
ClickHouse-паузы молча отменял переиздание снапшота ML-лимитов — то есть
kill switch, не опубликованный при PUT, не публиковался и потом. Теперь
каждая задача — отдельная задача APScheduler в своём try, сбой виден в
``scheduler_job_failures_total{task}``; переиздание — раз в 60 с. Паузы по
daily_limit нет совсем (B22): лимит соблюдают eligible_campaigns и
транзакция начисления, статус кампании не меняется.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from app import scheduling
from app.api.ml_limits import SNAPSHOT_KEY
from app.models import MlLimit
from app.scheduling import (
    SCHEDULER_JOB_FAILURES,
    CampaignScheduler,
    run_job,
)
from apscheduler.triggers.interval import IntervalTrigger
from prometheus_client import REGISTRY, Counter, Gauge

from tests.unit.fakes import FakeRedis, FakeSession

JOBS = {
    "complete-expired-campaigns",
    "stop-finished-experiments",
    "export-budget-metrics",
    "export-online-ctr",
    "export-unpaid-purchases",
    "export-etl-quarantine",
    "export-etl-stages",
    "export-operation-requests",
    "export-ml-training",
    "export-postgres-backup",
    "check-budget-ledger",
    "pay-due-cashback",
    "republish-ml-limits",
}
INTERVAL_SECONDS = {  # остальные — общий
    "republish-ml-limits": 60,
    "check-budget-ledger": 3600,
    "pay-due-cashback": 3600,
}


def _failures(job: str) -> float:
    return REGISTRY.get_sample_value("scheduler_job_failures_total", {"task": job}) or 0.0


async def test_every_job_is_scheduled_on_its_own():
    sched = CampaignScheduler(object(), redis_client=FakeRedis(), interval_minutes=15)
    sched.start()
    try:
        jobs = {job.id: job for job in sched._scheduler.get_jobs()}
    finally:
        sched.shutdown()
    assert set(jobs) == JOBS  # ClickHouse-паузы больше нет
    for name, job in jobs.items():
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval.total_seconds() == INTERVAL_SECONDS.get(name, 15 * 60), name
        assert job.func is run_job and job.args[0] == name
        assert job.next_run_time is not None  # первый прогон — сразу
    # серии счётчика заведены с нуля — алерт на increase() видит первый сбой
    for name in JOBS:
        assert REGISTRY.get_sample_value("scheduler_job_failures_total", {"task": name}) is not None


async def test_failing_job_is_counted_and_does_not_stop_the_others(monkeypatch):
    ran: list[str] = []

    async def _boom(_db):
        raise ConnectionError("postgres is down")

    def _record(name):
        async def _job(*_a):
            ran.append(name)

        return _job

    async def _pay(_db, *, tz):
        ran.append(f"pay in {tz}")

    monkeypatch.setattr(scheduling, "complete_expired_campaigns", _boom)
    monkeypatch.setattr(scheduling, "stop_finished_experiments", _record("experiments"))
    monkeypatch.setattr(scheduling, "export_budget_metrics", _record("budget"))
    monkeypatch.setattr(scheduling, "export_online_ctr", _record("ctr"))
    monkeypatch.setattr(scheduling, "export_unpaid_purchases", _record("unpaid"))
    monkeypatch.setattr(scheduling, "export_etl_quarantine", _record("etl"))
    monkeypatch.setattr(scheduling, "export_etl_stages", _record("stages"))
    monkeypatch.setattr(scheduling, "export_ml_training", _record("ml"))
    monkeypatch.setattr(scheduling, "export_postgres_backup", _record("backup"))
    monkeypatch.setattr(scheduling, "export_operation_requests", _record("requests"))
    monkeypatch.setattr(scheduling, "check_budget_ledger", _record("ledger"))
    monkeypatch.setattr(scheduling, "pay_due_cashback", _pay)
    monkeypatch.setattr(scheduling, "republish_ml_limits_snapshot", _record("republish"))
    before = {name: _failures(name) for name in JOBS}

    sched = CampaignScheduler(object(), redis_client=FakeRedis(), payout_timezone="Asia/Omsk")
    sched.start()  # все задачи стартуют сразу
    try:
        for _ in range(50):
            if len(ran) == len(JOBS) - 1:
                break
            await asyncio.sleep(0.02)
    finally:
        sched.shutdown()

    assert sorted(ran) == [
        "backup",
        "budget",
        "ctr",
        "etl",
        "experiments",
        "ledger",
        "ml",
        "pay in Asia/Omsk",
        "republish",
        "requests",
        "stages",
        "unpaid",
    ]
    assert _failures("complete-expired-campaigns") == before["complete-expired-campaigns"] + 1
    for name in JOBS - {"complete-expired-campaigns"}:
        assert _failures(name) == before[name]


@pytest.mark.parametrize(
    "now,start",
    [
        # В Москве 1 марта уже наступило, в UTC ещё 28 февраля.
        (datetime(2026, 2, 28, 21, 0, tzinfo=UTC), datetime(2026, 2, 28, 21, 0, tzinfo=UTC)),
        (datetime(2026, 2, 28, 20, 59, tzinfo=UTC), datetime(2026, 1, 31, 21, 0, tzinfo=UTC)),
        (datetime(2026, 1, 31, 12, 0, tzinfo=UTC), datetime(2025, 12, 31, 21, 0, tzinfo=UTC)),
    ],
)
def test_payout_month_starts_at_moscow_midnight(now, start):
    assert scheduling.month_start(now, ZoneInfo("Europe/Moscow")) == start


async def test_run_job_swallows_and_counts():
    async def _boom():
        raise RuntimeError("redis is down")

    before = _failures("republish-ml-limits")
    await run_job("republish-ml-limits", _boom)  # не бросает
    assert _failures("republish-ml-limits") == before + 1
    assert SCHEDULER_JOB_FAILURES._name == "scheduler_job_failures"


def _success(task: str) -> float:
    value = REGISTRY.get_sample_value(
        "scheduler_job_last_success_timestamp_seconds", {"task": task}
    )
    assert value is not None, task
    return value


async def test_only_a_success_moves_the_mark():
    async def _ok():
        pass

    async def _boom():
        raise RuntimeError("postgres is down")

    # Планировщик не запущен: отметка — время старта сервиса, и она стареет.
    started = time.time()
    CampaignScheduler(object(), interval_minutes=5)
    assert all(_success(name) >= started for name in JOBS)
    assert {
        name: REGISTRY.get_sample_value("scheduler_job_interval_seconds", {"task": name})
        for name in JOBS
    } == {name: INTERVAL_SECONDS.get(name, 5 * 60) for name in JOBS}

    scheduling.SCHEDULER_JOB_SUCCESS.labels(task="pay-due-cashback").set(1.0)
    await run_job("pay-due-cashback", _boom)
    assert _success("pay-due-cashback") == 1.0
    await run_job("pay-due-cashback", _ok)
    assert _success("pay-due-cashback") >= started


def test_the_alert_reads_the_labels_prometheus_keeps():
    """``job`` и ``instance`` Prometheus ставит сам, а метку метрики с таким именем
    переименовывает: алерт по ней никогда не сработал бы."""
    metrics = [m for m in vars(scheduling).values() if isinstance(m, Counter | Gauge)]
    assert len(metrics) > 10
    for metric in metrics:
        assert not {"job", "instance"} & set(metric._labelnames), metric._name
    rules = (
        Path(__file__).resolve().parents[4] / "infrastructure/prometheus/alerts.yml"
    ).read_text(encoding="utf-8")
    rule = rules.split("- alert: SchedulerJobOverdue", 1)[1].split("- alert:", 1)[0]
    for metric in (scheduling.SCHEDULER_JOB_SUCCESS, scheduling.SCHEDULER_JOB_INTERVAL):
        assert metric._name in rule


async def test_republish_job_publishes_the_db_state(monkeypatch):
    """Задача republish-ml-limits берёт лимиты из БД — то, что PUT сохранил,
    но не смог опубликовать (503), доходит до Redis без нового PUT."""
    from decimal import Decimal

    db = FakeSession()
    db.put(
        MlLimit(
            segment_bucket="mass",
            min_rate=Decimal("1"),
            max_rate=Decimal("4"),
            daily_budget=Decimal("1"),
            enabled=False,
        )
    )

    class _Session:
        def __init__(self, *_a, **_kw):
            pass

        async def __aenter__(self):
            return db

        async def __aexit__(self, *_exc):
            return False

    import sqlalchemy.ext.asyncio

    monkeypatch.setattr(sqlalchemy.ext.asyncio, "AsyncSession", _Session)
    redis = FakeRedis(fail=True)
    before = _failures("republish-ml-limits")
    job = dict((n, j) for n, j, _ in CampaignScheduler(object(), redis_client=redis).jobs())[
        "republish-ml-limits"
    ]

    await run_job("republish-ml-limits", job)  # Redis лежит
    assert _failures("republish-ml-limits") == before + 1 and redis.data == {}

    redis.fail = False  # Redis вернулся
    await run_job("republish-ml-limits", job)
    snap = json.loads(redis.data[SNAPSHOT_KEY][1])
    assert snap["buckets"]["mass"] == {"min_rate": 1.0, "max_rate": 4.0, "enabled": False}
    assert _failures("republish-ml-limits") == before + 1


@pytest.mark.parametrize("name", ["pause_overspent_campaigns", "DAILY_SPENT_SQL"])
def test_no_daily_limit_pause_remains(name):
    """B22: пауза по запросу в ClickHouse (таблицы начислений там нет) была
    мертва; дневной лимит больше не меняет статус кампании."""
    assert not hasattr(scheduling, name)


def test_complete_expired_is_compare_and_set():
    sql = " ".join(str(scheduling.COMPLETE_EXPIRED_SQL).split())
    # архивная кампания статус не меняет — ни через API, ни планировщиком
    assert (
        "WHERE status IN ('ACTIVE', 'PAUSED') AND archived_at IS NULL " "AND end_date <= now()"
    ) in sql


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, rows):
        self.rows, self.sql = rows, []

    async def execute(self, stmt, *_a, **_kw):
        self.sql.append(str(stmt))
        return _Result(self.rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Engine:
    def __init__(self, rows):
        self.conn = _Conn(rows)

    def begin(self):
        return self.conn

    def connect(self):
        return self.conn


async def test_complete_expired_runs_the_cas_update_in_a_transaction():
    engine = _Engine([("c1",), ("c2",)])
    assert await scheduling.complete_expired_campaigns(engine) == 2
    assert engine.conn.sql == [str(scheduling.COMPLETE_EXPIRED_SQL)]
    assert await scheduling.complete_expired_campaigns(_Engine([])) == 0


async def test_export_online_ctr_skips_versions_without_responses():
    from types import SimpleNamespace

    engine = _Engine(
        [SimpleNamespace(model_version="7", ctr=0.25), SimpleNamespace(model_version="8", ctr=None)]
    )
    assert await scheduling.export_online_ctr(engine) == 1
    assert REGISTRY.get_sample_value("ml_online_ctr", {"model_version": "7"}) == 0.25
    assert REGISTRY.get_sample_value("ml_online_ctr", {"model_version": "8"}) is None


async def test_republish_without_redis_is_a_no_op():
    await scheduling.republish_ml_limits_snapshot(object(), None)


async def test_budget_ledger_check_reports_only_current_mismatches():
    from types import SimpleNamespace

    def _drift(campaign_id: str, name: str):
        return REGISTRY.get_sample_value(
            "campaign_ledger_drift_rub", {"campaign_id": campaign_id, "name": name}
        )

    rows = [SimpleNamespace(campaign_id="c1", name="АЗС", drift=Decimal("-12.50"))]
    assert await scheduling.check_budget_ledger(_Engine(rows)) == 1
    assert _drift("c1", "АЗС") == -12.5
    # расхождение устранено — серии нет, алерт гаснет
    assert await scheduling.check_budget_ledger(_Engine([])) == 0
    assert _drift("c1", "АЗС") is None
