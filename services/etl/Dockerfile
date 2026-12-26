# =====================================================================
# services/etl/Dockerfile — multi-stage; final tag airflow/etl:0.1
#
# Stage 1 builds the cashback-etl wheel; stage 2 installs it on top of the
# official Airflow image, so the same image powers scheduler / webserver /
# worker.
#
# Same scheme as recommendation_api: requirements.lock (fully pinned, see
# pyproject.toml) goes in first, then the wheel with --no-deps. The slim base
# has no providers beyond Airflow's own: what we need is in the lock file.
# =====================================================================

# ---- builder -------------------------------------------------------
FROM python:3.11-slim AS builder

WORKDIR /src
COPY pyproject.toml ./
COPY app ./app

RUN pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

# ---- runtime -------------------------------------------------------
FROM apache/airflow:slim-2.11.2-python3.12 AS runtime

ARG ETL_HOME=/opt/etl
ENV PYTHONPATH=${ETL_HOME} \
    AIRFLOW__CORE__LOAD_EXAMPLES=False

USER root
RUN mkdir -p ${ETL_HOME} /data/staging /data/training \
 && chown -R airflow:0 ${ETL_HOME} /data

COPY --chown=airflow:0 app  ${ETL_HOME}/app
COPY --chown=airflow:0 dags ${ETL_HOME}/dags
COPY --chown=airflow:0 pyproject.toml requirements.lock ${ETL_HOME}/
COPY --from=builder --chown=airflow:0 /wheels /tmp/wheels

USER airflow

# AIRFLOW_VERSION is set by the base image: the lock file must hold the same
# one. `pip check` + importing every app module fail the build if the result
# is not a consistent environment the ETL code can run in.
RUN grep -qx "apache-airflow==${AIRFLOW_VERSION}" ${ETL_HOME}/requirements.lock \
 && pip install --no-cache-dir --no-deps -r ${ETL_HOME}/requirements.lock \
 && pip install --no-cache-dir --no-deps /tmp/wheels/cashback_etl-*.whl \
 && pip check \
 && python -c "import importlib, pkgutil, app; [importlib.import_module('app.' + m.name) for m in pkgutil.iter_modules(app.__path__)]" \
 && rm -rf /tmp/wheels
