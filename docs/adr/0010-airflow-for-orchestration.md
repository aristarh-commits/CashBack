# 0010 — Apache Airflow as the workflow orchestrator

* **Status:** Accepted
* **Date:** 2025-12-20

## Context

The platform has two scheduled multi-step workflows:

* `cashback_daily_etl` (chapter 3.1, listing 3.3) — daily 02:00 UTC,
  five tasks: `check_kafka_lag → extract_transactions →
  validate_and_cleanse → load_to_clickhouse → compute_rfm_features`;
* `ml_retrain_pipeline` — weekly Mondays 03:00 UTC,
  `export_training_data → train_model → validate_model →
  promote_if_better` with a `rollback_on_failure` trigger-rule task.
  **Removed (B44, see the amendment below).**

Both workflows need: retries, exponential back-off, alerting on
failure, structured logging, observability via UI.

## Alternatives

| Option | Pros | Cons |
|--------|------|------|
| **Apache Airflow 2.11** | Proven; rich UI; Python-native DAGs; broad operator catalogue; battle-tested in finance. | Heavyweight (scheduler + webserver + metastore); LocalExecutor caps at one machine. |
| Prefect 3 | Pythonic; cloud option. | Smaller ecosystem; fewer operators. |
| Dagster | Software-defined assets; strong typing. | Operationally lighter, but less ubiquitous in fintech. |
| Argo Workflows | Native K8s; container-per-step. | Steeper auth setup; YAML-heavy. |
| Plain cron + Bash | Trivial. | No retries, no UI, no DAG visualisation. |

## Decision

**Apache Airflow 2.11.2** with **LocalExecutor** in this thesis stack
(scheduler does the actual task execution — no Celery worker). For
production we ship an `airflow-worker` service profile gated behind
`docker compose --profile celery` and a Helm-chart toggle, so the
operator can switch executors without touching DAGs.

DAGs live in `services/etl/dags/`:

* `cashback_daily_etl.py` — listing 3.3 verbatim. `schedule="0 2 * * *"`,
  `catchup=False`, `max_active_runs=1`, `retries=3`, `retry_delay=5min`,
  `on_failure_callback` per task.
* ~~`ml_retrain_pipeline.py`~~ — removed in B44 (amendment below).

Airflow uses Postgres as its metastore (separate database `airflow`
provisioned by `infrastructure/postgres/init/01-init-databases.sh`).

The custom Airflow image (`airflow/etl:0.1`,
`services/etl/Dockerfile`) bundles the ETL package so the DAG bodies
can `from app.kafka_consumer import TransactionConsumer` without a
PYTHONPATH dance. Its packages come from `services/etl/requirements.lock`:
the versions Airflow was tested with, raised where they had known
vulnerabilities.

## Consequences

* + DAG UI gives operators a clear view of every nightly run + per-task
  logs.
* + Trigger-via-API is trivial — see `scripts/trigger_etl.sh` calling
  `/api/v1/dags/cashback_daily_etl/dagRuns`.
* + Retries and backoff handled by the framework — DAG code stays
  business-focused.
* − Three Airflow processes (init / scheduler / webserver) at idle
  consume ~600 MB. Acceptable trade-off; documented in
  `helm/cashback/values.yaml: etlWorker.resources`.
* − Cold-start of a DAG run is a few seconds (parsing). All DAGs
  finish in well under their schedule's slot.

## Amendment (B44): retraining is not an Airflow DAG

`ml_retrain_pipeline` called an HTTP service `ml-training:8004` that never
existed (the ML image is a one-shot CLI), treated an unreachable
validation as «passed» and, on any upstream failure including the data
export, rolled back a healthy Production model. It also ran at the same
time as the Helm CronJob, so the cluster had two retraining schedules.

The Airflow image deliberately carries no ML dependencies (LightGBM,
MLflow, SHAP clash with the Airflow constraints), so the DAG cannot run
the training code itself. Retraining has one executor:
`python -m app.cli train-all` in the `ml-training` image — the Helm
CronJob `cronjob-ml-retrain.yaml` (Mondays 03:00 UTC, after the 02:00
daily ETL; `concurrencyPolicy: Forbid`) and `make train-models` locally.
Validation is fail-closed and rollback happens only after a failed
promotion (`services/ml_training/app/promote_model.py`).

## Amendment: Airflow 2 gets no more security fixes

The advisories left in 2.11.2 are fixed only in Airflow 3. They are about the
web UI and API, which only one administrator uses and no Ingress exposes, so
we stay for now. Airflow 3 replaces the web server, the API and the DAG
processor: moving there is a separate piece of work.

## References

* `services/etl/dags/cashback_daily_etl.py`
* `helm/cashback/templates/cronjob-ml-retrain.yaml` — retraining (B44)
* `scripts/trigger_etl.sh`
* `services/etl/Dockerfile`
* `helm/cashback/templates/deployment-etl-worker.yaml`
