# =====================================================================
# db-migrations — схема Postgres (Alembic) и ClickHouse (SQL-файлы).
#
# В Helm-чарте этим образом работают Job миграций и initContainer-ы
# сервисов (migrate.py upgrade | wait). Контекст сборки — корень
# репозитория: SQL ClickHouse лежит в infrastructure/.
#
#   docker build -f db_migrations/Dockerfile -t cashback/db-migrations .
# =====================================================================
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY db_migrations/requirements.txt ./
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

COPY db_migrations/alembic.ini db_migrations/migrate.py ./
COPY db_migrations/migrations ./migrations
COPY infrastructure/clickhouse/migrations ./clickhouse

USER 1000
ENTRYPOINT ["python", "migrate.py"]
CMD ["upgrade"]
