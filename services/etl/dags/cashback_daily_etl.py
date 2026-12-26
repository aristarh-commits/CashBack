"""cashback_daily_etl — chapter 3.1, listing 3.3.

Runs daily at 02:00, drains the previous 24h of Kafka events, validates &
cleanses them, loads into ClickHouse, and recomputes RFM features net of the
refunds transaction_listener recorded.

Only purchases of customers with consent are loaded and used:
``sync_personal_data`` runs before the load, anonymises the customers who asked
for it and refreshes the list of consents in ClickHouse.

Kafka offsets are committed by a dedicated task, ``commit_kafka_offsets``,
only after ``load_to_clickhouse`` succeeded: extract records the offsets
it staged in a manifest instead of committing them, so a failure anywhere
before that makes the next run re-read the same messages (the loader
skips rows that are already in ClickHouse).

Nothing a single message or row can do blocks the pipeline, and nothing is
dropped silently:

* messages that can never be decoded -> ``dead_letter_*.jsonl`` (extract);
  a Schema Registry outage fails extract instead, so nothing is committed;
* records the validator rejects -> ``rejected_*.jsonl`` with rule + reason;
* rows ClickHouse still rejects -> ``ch_rejected_*.jsonl`` (load).

All of them sit next to the staged batch. After the commit
``report_quarantine`` writes how many wait for a person to
``etl_quarantine_open`` (Postgres): campaign_manager exports the numbers and
Prometheus alerts on them. ``check_quarantine`` also fails the run when messages
or rows were dead-lettered / quarantined, so it does not look like a clean one.

``find_unpaid_purchases`` reconciles the loaded purchases with the accruals:
what should have been paid and was not goes to ``unpaid_purchases`` (Postgres).
Findings do not fail the run — campaign_manager exports their number and
Prometheus alerts on it.

``rank_categories`` counts the buyers of every category (``category_popularity``,
Postgres): recommendation_api shows offers to new customers in that order.

Every stage ends by noting that it succeeded (``etl_stage_success``, Postgres).
Prometheus alerts when a note is older than a nightly run allows, whether the
stage failed, was never reached or the whole run did not start.

``clean_staging`` deletes old files that are loaded or resolved and
``clean_airflow_history`` — old runs of all the DAGs with their logs. They wait
for nothing: a volume that is already full must not keep them from running.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from airflow.decorators import dag, task

log = logging.getLogger(__name__)


DEFAULT_ARGS: dict[str, Any] = {
    "owner": "cashback-etl",
    "retries": 3,
    "retry_delay": timedelta(minutes=5),
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    # A hung broker / ClickHouse must fail the task, not hold the only run.
    "execution_timeout": timedelta(hours=2),
}


def _alert_on_failure(context: dict[str, Any]) -> None:
    """Failure callback: a log line. People hear from Prometheus (app/stages.py)."""
    ti = context.get("task_instance")
    log.error(
        "etl_task_failed | task=%s dag=%s exec=%s log_url=%s",
        getattr(ti, "task_id", None),
        getattr(ti, "dag_id", None),
        context.get("execution_date"),
        getattr(ti, "log_url", None),
    )


@dag(
    dag_id="cashback_daily_etl",
    description="Daily ETL: Kafka → validate → ClickHouse → RFM features",
    schedule="0 2 * * *",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,
    # A paused DAG never runs on schedule: it would need a manual unpause
    # after every fresh start of the stack.
    is_paused_upon_creation=False,
    default_args=DEFAULT_ARGS,
    tags=["cashback", "etl"],
)
def cashback_daily_etl() -> None:
    # ---------- 0) whose data may be used ----------------------------
    @task(on_failure_callback=_alert_on_failure)
    def sync_personal_data() -> dict:
        """Anonymise on request, then tell ClickHouse who has given consent.

        Before the load, so that nothing of an erased customer comes back."""
        from app import clickhouse, personal_data, stages
        from app.settings import get_settings

        cfg = get_settings()
        summary = personal_data.update(clickhouse.connect(cfg), cfg.postgres_dsn)
        stages.succeeded("personal_data", cfg.postgres_dsn)
        return summary

    # ---------- 1) check Kafka lag ----------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def check_kafka_lag() -> dict:
        """Lag of the ETL's own consumer group (what this run is about to read)."""
        from app.kafka_consumer import consumer_group_lag
        from app.settings import get_settings

        cfg = get_settings()
        lag = asyncio.run(
            consumer_group_lag(
                cfg.kafka_topic_transactions,
                cfg.kafka_consumer_group,
                cfg.kafka_options(),
            )
        )
        total = sum(lag.values())
        log.info("kafka lag of group %s: %d message(s)", cfg.kafka_consumer_group, total)
        # str keys: XCom is JSON.
        return {
            "topic": cfg.kafka_topic_transactions,
            "lag": total,
            "lag_per_partition": {str(p): n for p, n in lag.items()},
        }

    # ---------- 2) extract from Kafka into Parquet -------------------
    @task(on_failure_callback=_alert_on_failure)
    def extract_transactions(_lag: dict) -> str:
        """Stage messages as Parquet; returns the manifest path (offsets NOT committed)."""
        from app.kafka_consumer import StagingWriter, TransactionConsumer
        from app.settings import get_settings

        cfg = get_settings()
        staging = StagingWriter(cfg.staging_dir)
        consumer = TransactionConsumer(
            kafka=cfg.kafka_options(),
            registry=cfg.registry_options(),
            topic=cfg.kafka_topic_transactions,
            staging=staging,
            group_id=cfg.kafka_consumer_group,
        )

        async def _run():
            await consumer.start()
            try:
                return await consumer.drain(max_batches=200, max_empty_polls=3)
            finally:
                await consumer.stop()

        manifest = asyncio.run(_run())
        path = staging.write_manifest(manifest)
        log.info(
            "extracted %d records in %d parquet batches, %d dead letters; manifest=%s",
            manifest.records,
            len(manifest.files),
            manifest.dead_letter_count,
            path,
        )
        if manifest.dead_letter_count:
            log.warning("dead letters staged: %s", manifest.dead_letter_files)
        return str(path)

    # ---------- 3) validate & cleanse --------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def validate_and_cleanse(manifest_path: str) -> list[str]:
        """Write ``*.clean.parquet`` (valid records) and ``rejected_*.jsonl`` per batch."""
        from collections import Counter

        import pyarrow as pa
        import pyarrow.parquet as pq
        from app import clickhouse
        from app.jsonl import write_jsonl
        from app.kafka_consumer import ExtractManifest
        from app.settings import get_settings
        from app.validator import DataValidator, cleanse

        parquet_paths = ExtractManifest.read(manifest_path).files
        if not parquet_paths:
            return []

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        validator = DataValidator(ch_client=ch)

        async def _validate_all() -> list[str]:
            cleansed_paths: list[str] = []
            for p in parquet_paths:
                table = pq.read_table(p, partitioning=None)
                records = table.to_pylist()
                report = await validator.validate_batch(records)
                log.info(
                    "validated path=%s ok=%d err=%d (rate=%.4f)",
                    p,
                    len(report.valid),
                    len(report.errors),
                    report.error_rate(),
                )
                if report.errors:
                    stamp = Path(p).name.split(".", 1)[0].removeprefix("batch_")
                    rejected = write_jsonl(
                        Path(p).with_name(f"rejected_{stamp}.jsonl"),
                        [
                            {"rule": e.rule, "reason": e.reason, "record": e.record}
                            for e in report.errors
                        ],
                    )
                    log.warning(
                        "rejected %d records of %s by rule %s -> %s",
                        len(report.errors),
                        p,
                        dict(Counter(e.rule for e in report.errors)),
                        rejected,
                    )
                if report.valid:
                    # Re-write cleansed Parquet next to the source file; R4
                    # parsed every transaction_date, cleanse() stores it as UTC.
                    cleansed_path = p.replace(".parquet", ".clean.parquet")
                    pq.write_table(
                        pa.Table.from_pylist([cleanse(r) for r in report.valid]),
                        cleansed_path,
                    )
                    cleansed_paths.append(cleansed_path)
            return cleansed_paths

        return asyncio.run(_validate_all())

    # ---------- 4) load to ClickHouse --------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def load_to_clickhouse(clean_paths: list[str], personal: dict) -> dict:
        """Load the cleansed files; rows ClickHouse rejects are quarantined, not fatal.

        Purchases of customers without consent are left out (counted, not stored)."""
        if not clean_paths:
            return {
                "rows": 0,
                "without_consent": 0,
                "quarantined_rows": 0,
                "quarantine_files": [],
            }
        if not personal["customers"]:
            # Every purchase would be dropped as "no consent" and committed past.
            raise RuntimeError("no customers in Postgres: load them before the purchases")
        from app import clickhouse
        from app.ch_loader import ClickHouseLoader
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        loader = ClickHouseLoader(ch)
        rows = loader.load_paths(clean_paths)
        log.info(
            "loaded total_rows=%d without_consent=%d quarantined_rows=%d",
            rows,
            loader.rows_without_consent,
            loader.quarantined_rows,
        )
        return {
            "rows": rows,
            "without_consent": loader.rows_without_consent,
            "quarantined_rows": loader.quarantined_rows,
            "quarantine_files": loader.quarantine_files,
        }

    # ---------- 5) refunds: Postgres -> ClickHouse --------------------
    @task(on_failure_callback=_alert_on_failure)
    def load_refunds(_personal: dict) -> int:
        from app import clickhouse, refunds
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        return refunds.load_refunds(ch, cfg.postgres_dsn)

    # ---------- 5a) compute RFM features -----------------------------
    @task(on_failure_callback=_alert_on_failure)
    def compute_rfm_features(_loaded: dict, _refunds: int) -> int:
        import redis
        from app import clickhouse
        from app.feature_eng import RFMComputer
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        rds = redis.Redis.from_url(cfg.redis_url, decode_responses=True)
        rfm = RFMComputer(ch, rds, ttl_seconds=cfg.feature_ttl_seconds)
        users = rfm.run(window_days=cfg.rfm_window_days)
        log.info("rfm_users=%d", users)
        return users

    # ---------- 5b) RFM quintile → users.rfm_score (campaign filter) --
    @task(on_failure_callback=_alert_on_failure)
    def update_rfm_scores(_users: int) -> int:
        from app import clickhouse, stages
        from app.rfm_score import update_users
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        changed = update_users(ch, cfg.postgres_dsn)
        log.info("rfm_scores_changed=%d", changed)
        stages.succeeded("features", cfg.postgres_dsn)
        return changed

    # ---------- 5c) what customers buy: order for the new ones --------
    @task(on_failure_callback=_alert_on_failure)
    def rank_categories(_loaded: dict, _refunds: int) -> int:
        from app import clickhouse, popularity, stages
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        categories = popularity.update(ch, cfg.postgres_dsn, window_days=cfg.rfm_window_days)
        stages.succeeded("popularity", cfg.postgres_dsn)
        return categories

    # ---------- 5d) what cashback adds: offered vs control group ------
    @task(on_failure_callback=_alert_on_failure)
    def measure_campaign_effect(_loaded: dict, _refunds: int) -> int:
        from app import clickhouse, effect, stages
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        measured = effect.measure(ch, cfg.postgres_dsn)
        stages.succeeded("effect", cfg.postgres_dsn)
        return measured

    # ---------- 5e) purchases that should have been paid --------------
    @task(on_failure_callback=_alert_on_failure)
    def find_unpaid_purchases(_loaded: dict) -> dict:
        from app import clickhouse, reconcile, stages
        from app.settings import get_settings

        cfg = get_settings()
        ch = clickhouse.connect(cfg)
        summary = reconcile.find_unpaid_purchases(
            ch,
            cfg.postgres_dsn,
            lookback=timedelta(days=cfg.reconcile_lookback_days),
            settle=timedelta(minutes=cfg.reconcile_settle_minutes),
        )
        stages.succeeded("reconcile", cfg.postgres_dsn)
        return summary

    # ---------- 6) commit Kafka offsets -------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def commit_kafka_offsets(manifest_path: str, _loaded: dict) -> dict:
        """Commit exactly the offsets extract staged — runs only after a successful load.

        Idempotent: a retry never moves the group's offsets backwards.
        """
        from app.kafka_consumer import ExtractManifest, commit_offsets
        from app.settings import get_settings

        cfg = get_settings()
        manifest = ExtractManifest.read(manifest_path)
        committed = asyncio.run(commit_offsets(manifest, cfg.kafka_options()))
        manifest.committed_at = datetime.now(UTC).isoformat(timespec="seconds")
        manifest.write(Path(manifest_path))
        return {str(p): o for p, o in committed.items()}

    # ---------- 6b) the purchases are in ------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def note_load(_committed: dict) -> None:
        """Not a line in the commit task: that one must not depend on Postgres."""
        from app import stages
        from app.settings import get_settings

        stages.succeeded("load", get_settings().postgres_dsn)

    # ---------- 7) surface what was set aside -------------------------
    @task(on_failure_callback=_alert_on_failure)
    def check_quarantine(manifest_path: str, loaded: dict, _committed: dict) -> dict:
        """Fail the run (after the commit) if messages / rows were set aside.

        Dead letters and quarantined rows let the pipeline move on; this
        task keeps that from looking like a clean run. It fails without
        retries: re-running cannot change what was set aside.
        """
        from airflow.exceptions import AirflowFailException
        from app.kafka_consumer import ExtractManifest

        manifest = ExtractManifest.read(manifest_path)
        summary = {
            "dead_letters": manifest.dead_letter_count,
            "dead_letter_files": manifest.dead_letter_files,
            "quarantined_rows": loaded["quarantined_rows"],
            "quarantine_files": loaded["quarantine_files"],
        }
        if summary["dead_letters"] or summary["quarantined_rows"]:
            raise AirflowFailException(
                "data set aside, offsets committed past it; inspect / replay with "
                f"`python -m app.quarantine`: {summary}"
            )
        return summary

    # ---------- 8) let Prometheus know what waits for a person --------
    @task(on_failure_callback=_alert_on_failure)
    def report_quarantine(_committed: dict) -> dict:
        from app import quarantine, stages
        from app.settings import get_settings

        cfg = get_settings()
        counts = quarantine.report(Path(cfg.staging_dir), cfg.postgres_dsn)
        log.info("quarantine_open=%s", counts)
        stages.succeeded("quarantine", cfg.postgres_dsn)
        return counts

    # ---------- 9) old files ------------------------------------------
    @task(on_failure_callback=_alert_on_failure)
    def clean_staging() -> dict:
        from app import stages, staging_cleanup
        from app.settings import get_settings

        cfg = get_settings()
        summary = staging_cleanup.clean(
            Path(cfg.staging_dir), keep=timedelta(days=cfg.staging_retention_days)
        )
        stages.succeeded("cleanup", cfg.postgres_dsn)
        return summary

    # ---------- 10) old runs of Airflow itself ------------------------
    @task(on_failure_callback=_alert_on_failure)
    def clean_airflow_history() -> dict:
        from app import airflow_history, stages
        from app.settings import get_settings

        cfg = get_settings()
        summary = airflow_history.clean(keep=timedelta(days=cfg.airflow_history_days))
        stages.succeeded("history", cfg.postgres_dsn)
        return summary

    # ---------- DAG wiring -------------------------------------------
    personal = sync_personal_data()
    lag = check_kafka_lag()
    manifest = extract_transactions(lag)
    cleansed = validate_and_cleanse(manifest)
    loaded = load_to_clickhouse(cleansed, personal)
    refunds_loaded = load_refunds(personal)
    update_rfm_scores(compute_rfm_features(loaded, refunds_loaded))
    rank_categories(loaded, refunds_loaded)
    measure_campaign_effect(loaded, refunds_loaded)
    find_unpaid_purchases(loaded)
    committed = commit_kafka_offsets(manifest, loaded)
    note_load(committed)
    check_quarantine(manifest, loaded, committed)
    report_quarantine(committed)
    clean_staging()
    clean_airflow_history()


dag = cashback_daily_etl()
