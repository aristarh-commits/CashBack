"""Миграции одной командой — точка входа образа ``db-migrations``.

``python migrate.py upgrade``
    Дождаться Postgres, накатить Alembic до ``head``, затем SQL-файлы
    ClickHouse. Повторный запуск безвреден; два запуска одновременно
    выстраиваются в очередь (advisory lock).

``python migrate.py wait``
    Дождаться, пока схема Postgres не старее ревизии этого образа. Чарт
    запускает это в initContainer сервисов: новые поды не стартуют раньше
    своей схемы, а старые тем временем продолжают работать.

База новее образа (откат релиза: ревизии образу неизвестны) — не ошибка:
``upgrade`` ничего не меняет, ``wait`` пропускает.

Окружение: ``POSTGRES_DSN`` (драйвер в схеме не важен), ``CLICKHOUSE_HOST``
(пусто — ClickHouse пропускается), ``CLICKHOUSE_HTTP_PORT``,
``CLICKHOUSE_USER``, ``CLICKHOUSE_PASSWORD``, ``CLICKHOUSE_DB``,
``CLICKHOUSE_SECURE=true`` — HTTPS (порт тогда 8443), ``TLS_CA_FILE`` — свой
центр сертификации, если публичные этот сертификат не подписывали,
``MIGRATE_TIMEOUT_SECONDS`` — сколько ждать базы (по умолчанию 300).
"""

from __future__ import annotations

import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

HERE = Path(__file__).resolve().parent
# В образе SQL лежит рядом, в репозитории — в infrastructure/.
CLICKHOUSE_SQL_DIR = HERE / "clickhouse"
if not CLICKHOUSE_SQL_DIR.is_dir():
    CLICKHOUSE_SQL_DIR = HERE.parent / "infrastructure" / "clickhouse" / "migrations"
LOCK_ID = 0x0CA5_BACC  # ключ pg_advisory_lock, общий для всех запусков
POLL_SECONDS = 2.0


def log(message: str) -> None:
    print(f">> {message}", flush=True)


def psycopg2_url(dsn: str) -> str:
    """DSN сервисов (``postgresql+asyncpg://``) → тот же адрес для psycopg2."""
    return re.sub(r"^postgres(ql)?(\+\w+)?://", "postgresql+psycopg2://", dsn)


def alembic_config() -> Config:
    config = Config(str(HERE / "alembic.ini"))
    config.set_main_option("script_location", str(HERE / "migrations"))
    return config


def schema_state(engine: Engine, script: ScriptDirectory) -> str:
    """``current`` | ``behind`` | ``newer`` — схема БД против ревизий образа."""
    with engine.connect() as conn:
        applied = set(MigrationContext.configure(conn).get_current_heads())
    if applied == set(script.get_heads()):
        return "current"
    known = {revision.revision for revision in script.walk_revisions()}
    return "newer" if applied - known else "behind"


def wait_until(ready, what: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while not ready():
        if time.monotonic() >= deadline:
            raise SystemExit(f"!! {what}: не дождались за {timeout:.0f} с")
        time.sleep(POLL_SECONDS)


def postgres_answers(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except OperationalError as exc:
        log(f"Postgres пока недоступен: {str(exc.orig).strip().splitlines()[0]}")
        return False


def upgrade_postgres(engine: Engine, timeout: float) -> None:
    wait_until(lambda: postgres_answers(engine), "Postgres", timeout)
    config = alembic_config()
    script = ScriptDirectory.from_config(config)
    # Блокировка — на отдельном соединении: alembic открывает своё.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        lock.execute(text("SELECT pg_advisory_lock(:id)"), {"id": LOCK_ID})
        try:
            state = schema_state(engine, script)
            if state == "newer":
                log("схема Postgres новее этого образа — оставляю как есть")
            else:
                command.upgrade(config, "head")
                log(f"Postgres: {', '.join(script.get_heads())}")
        finally:
            lock.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})


def sql_statements(sql: str) -> list[str]:
    """Операторы файла: HTTP-интерфейс ClickHouse берёт их по одному."""
    without_comments = re.sub(r"--[^\n]*", "", sql)
    return [part.strip() for part in without_comments.split(";") if part.strip()]


def clickhouse(query: str, database: str | None = None) -> str:
    host, port = os.environ["CLICKHOUSE_HOST"], os.getenv("CLICKHOUSE_HTTP_PORT") or "8123"
    secure = os.getenv("CLICKHOUSE_SECURE", "").lower() == "true"
    params = f"?{urllib.parse.urlencode({'database': database})}" if database else ""
    request = urllib.request.Request(
        f"{'https' if secure else 'http'}://{host}:{port}/{params}",
        data=query.encode(),
        headers={
            "X-ClickHouse-User": os.getenv("CLICKHOUSE_USER") or "default",
            "X-ClickHouse-Key": os.getenv("CLICKHOUSE_PASSWORD") or "",
        },
    )
    context = ssl.create_default_context(cafile=os.getenv("TLS_CA_FILE") or None)
    try:
        with urllib.request.urlopen(request, timeout=60, context=context) as response:
            return response.read().decode()
    except urllib.error.HTTPError as exc:  # ответ есть — причина в его теле
        raise SystemExit(f"!! ClickHouse: {exc.read().decode(errors='replace').strip()}") from exc


def clickhouse_answers() -> bool:
    try:
        clickhouse("SELECT 1")
        return True
    except OSError as exc:
        log(f"ClickHouse пока недоступен: {exc}")
        return False


def upgrade_clickhouse(timeout: float) -> None:
    if not os.getenv("CLICKHOUSE_HOST"):
        log("CLICKHOUSE_HOST не задан — ClickHouse пропущен")
        return
    wait_until(clickhouse_answers, "ClickHouse", timeout)
    database = os.getenv("CLICKHOUSE_DB") or "cashback"
    if not re.fullmatch(r"\w+", database):
        raise SystemExit(f"!! CLICKHOUSE_DB: недопустимое имя {database!r}")
    # В управляемом ClickHouse базу создаёт облако, а пользователю сервиса
    # CREATE DATABASE запрещён, даже с IF NOT EXISTS.
    if clickhouse(f"EXISTS DATABASE {database}").strip() != "1":
        clickhouse(f"CREATE DATABASE {database}")
    for path in sorted(CLICKHOUSE_SQL_DIR.glob("*.sql")):
        for statement in sql_statements(path.read_text(encoding="utf-8")):
            clickhouse(statement, database)
        log(f"ClickHouse: {path.name}")


def wait_for_schema(engine: Engine, timeout: float) -> None:
    script = ScriptDirectory.from_config(alembic_config())

    def ready() -> bool:
        if not postgres_answers(engine):
            return False
        state = schema_state(engine, script)
        if state == "behind":
            log(f"жду миграций до {', '.join(script.get_heads())}")
        return state != "behind"

    wait_until(ready, "схема Postgres", timeout)
    log("схема Postgres готова")


def main(argv: list[str]) -> None:
    if argv not in (["upgrade"], ["wait"]):
        raise SystemExit("использование: python migrate.py upgrade | wait")
    dsn = os.getenv("POSTGRES_DSN")
    if not dsn:
        raise SystemExit("!! POSTGRES_DSN не задан")
    timeout = float(os.getenv("MIGRATE_TIMEOUT_SECONDS") or 300)
    engine = create_engine(
        psycopg2_url(dsn), pool_pre_ping=True, connect_args={"connect_timeout": 5}
    )
    try:
        if argv == ["wait"]:
            wait_for_schema(engine, timeout)
        else:
            upgrade_postgres(engine, timeout)
            upgrade_clickhouse(timeout)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main(sys.argv[1:])
