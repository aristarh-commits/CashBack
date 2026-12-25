# =====================================================================
# campaign_manager — multi-stage build (python:3.11-slim)
#
# Same scheme as recommendation_api: requirements.lock (fully pinned,
# regenerate as pyproject.toml says) goes into a venv with --no-deps, the
# package itself on top, and `pip check` fails the build if the lock is
# incomplete or out of sync with pyproject.toml.
# =====================================================================

FROM python:3.11-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

WORKDIR /build

RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc g++ \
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

# ---------------------------------------------------------------------
FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    LOG_LEVEL=INFO \
    API_HOST=0.0.0.0 \
    API_PORT=8002

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY app /app/app

EXPOSE 8002

HEALTHCHECK --interval=15s --timeout=3s --retries=10 --start-period=20s \
    CMD curl -fsS http://localhost:8002/health/live || exit 1

# --timeout-keep-alive больше, чем держат простаивающее соединение клиенты: httpx
# сервисов — 5 с, nginx — 60 с, Traefik — 90 с. С обычными 5 с сервер закрывал
# соединение в ту же секунду, когда клиент слал по нему запрос, — ответ 502.
# --timeout-graceful-shutdown: открытые SSE-потоки не держат остановку
# контейнера дольше 10 с (B36); обычно они закрываются сразу по SIGTERM.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8002", \
     "--proxy-headers", "--no-access-log", "--timeout-keep-alive", "95", "--timeout-graceful-shutdown", "10"]
