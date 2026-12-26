"""Очистка истории Airflow: запуски DAG'ов старше срока.

DAG ``cashback_operations`` идёт каждые пять минут — это сто тысяч запусков в
год. Сам Airflow ничего не удаляет: растёт его база, а журналы задач заполняют
том или диск узла.

Удаляются запуски со всем, что к ним относится (задачи, XCom, записи о событиях
задач), и файлы журналов. Остаются: последний запуск по расписанию каждого
DAG'а — от него Airflow считает следующий — и действия людей в интерфейсе (кто
запустил, остановил, поставил на паузу).
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import structlog

log = structlog.get_logger("etl.airflow_history")

# Таблицы Airflow, где строка относится к запуску. Без dag (сами DAG'и, а не их
# запуски) и без log: в ней вперемешку события задач и действия людей.
RUN_TABLES = ["dag_run", "job", "task_fail", "task_instance", "task_reschedule", "xcom"]

# Действия людей Airflow пишет от имени пользователя, события задач — от
# владельца DAG'а или пользователя контейнера.
CLEAN_LOG_SQL = """
DELETE FROM log
 WHERE dttm < :cutoff
   AND task_id IS NOT NULL
   AND COALESCE(owner, '') NOT IN (SELECT username FROM ab_user)
"""

# Последний запуск каждого DAG'а остаётся, поэтому из числа запусков вычтены DAG'и.
LEFT_SQL = """
SELECT (SELECT count(*) - count(DISTINCT dag_id) FROM dag_run WHERE start_date < :cutoff)
     + (SELECT count(*) FROM task_instance WHERE start_date < :cutoff)
     + (SELECT count(*) FROM job WHERE latest_heartbeat < :cutoff)
"""


def clean(*, keep: timedelta, now: Optional[datetime] = None) -> dict[str, int]:
    """Удаляет старое из базы и журналов; возвращает сводку (JSON — для XCom)."""
    from airflow.configuration import conf

    cutoff = (now or datetime.now(UTC)) - keep
    files = clean_logs(Path(conf.get("logging", "base_log_folder")), cutoff)
    summary = {"log_files": files, **clean_database(cutoff)}
    log.info("airflow_history_cleaned", cutoff=cutoff.isoformat(), **summary)
    return summary


def clean_database(cutoff: datetime) -> dict[str, int]:
    from airflow.utils import timezone
    from airflow.utils.db_cleanup import run_cleanup
    from airflow.utils.session import create_session
    from sqlalchemy import text

    def count(session: Any) -> int:
        return session.execute(text("SELECT count(*) FROM dag_run")).scalar_one()

    with create_session() as session:
        before = count(session)
    run_cleanup(
        clean_before_timestamp=timezone.coerce_datetime(cutoff),
        table_names=RUN_TABLES,
        confirm=False,
        skip_archive=True,
    )
    with create_session() as session:
        events = session.execute(text(CLEAN_LOG_SQL), {"cutoff": cutoff}).rowcount
        # Ошибку в таблице Airflow пишет в журнал и идёт дальше: без проверки
        # этап отметил бы успех, а история продолжала бы расти.
        left = session.execute(text(LEFT_SQL), {"cutoff": cutoff}).scalar_one()
        after = count(session)
    if left:
        raise RuntimeError(
            f"в базе Airflow осталось старых строк: {left}; причина — выше в журнале"
        )
    return {"runs": before - after, "events": events}


def clean_logs(folder: Path, cutoff: datetime) -> int:
    """Файлы журналов старше срока и опустевшие после них папки."""
    deleted = 0
    for path in sorted(folder.rglob("*")):
        # Ссылка scheduler/latest ведёт в папку текущего дня.
        if path.is_symlink() or not path.is_file():
            continue
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_mtime >= cutoff.timestamp():
                continue
            path.unlink()
            deleted += 1
            _remove_empty(path.parent, folder)
    return deleted


def _remove_empty(directory: Path, root: Path) -> None:
    with contextlib.suppress(OSError):  # не пуста
        while directory != root:
            directory.rmdir()
            directory = directory.parent
