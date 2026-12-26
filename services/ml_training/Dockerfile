# =====================================================================
# ml_training — multi-stage build (python:3.11-slim)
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

# lightgbm needs libgomp at runtime; gcc/g++ keep the door open for
# any source-only deps (implicit's BLAS bindings, scipy fall-back, …).
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc g++ libgomp1 \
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
    MLFLOW_TRACKING_URI=http://mlflow:5000 \
    MLFLOW_DISABLE_TELEMETRY=true

RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY app /app/app

RUN mkdir -p /data/ml-artifacts

CMD ["python", "-m", "app.cli", "--help"]
