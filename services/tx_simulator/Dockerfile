# =====================================================================
# tx_simulator — multi-stage build (python:3.11-slim)
#
# Same scheme as recommendation_api: requirements.lock (fully pinned,
# regenerate as pyproject.toml says) goes into a venv with --no-deps, the
# package itself on top, and `pip check` fails the build if the lock is
# incomplete or out of sync with pyproject.toml.
# =====================================================================

# ---- builder ---------------------------------------------------------
FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /build

RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc \
 && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv \
 && pip install --upgrade pip

# Dependency layer — rebuilt only when the lock changes.
COPY requirements.lock ./
RUN pip install --no-deps -r requirements.lock

COPY pyproject.toml ./
COPY app ./app

RUN pip install --no-deps . \
 && pip check

# ---- runtime ---------------------------------------------------------
FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    LOG_LEVEL=INFO \
    AVRO_SCHEMA_PATH=/app/schemas/transaction_event.avsc \
    PROFILES_PATH=/data/profiles.avro

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY app /app/app

RUN mkdir -p /data /app/schemas

CMD ["sleep", "infinity"]
