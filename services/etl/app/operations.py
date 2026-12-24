"""Действия с карантином ETL, о которых попросили на странице «Операции».

Файлы карантина лежат на томе ETL, и открыть их может только он. Поэтому
campaign_manager записывает просьбу администратора в ``operation_requests``
(миграция 023), а DAG ``cashback_operations`` раз в несколько минут исполняет
всё, что накопилось, — тем же кодом, что и команда ``app.quarantine``.

Просьба закрывается последней, после отчёта о том, что осталось. Поэтому
прерванный запуск её не теряет: следующий исполнит снова и увидит, что файл уже
разобран.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import structlog

from app import quarantine
from app.rfm_score import libpq_dsn
from app.settings import Settings

log = structlog.get_logger("etl.operations")

DONE, FAILED = "DONE", "FAILED"

TAKE_SQL = """
SELECT request_id::text, action, target, reason, requested_by_email
  FROM operation_requests
 WHERE status = 'PENDING' AND object = 'quarantine'
 ORDER BY requested_at, request_id
 LIMIT 1
   FOR UPDATE SKIP LOCKED
"""
FINISH_SQL = """
UPDATE operation_requests
   SET status = %s, result = %s, finished_at = now()
 WHERE request_id = %s
"""


def _path(staging_dir: Path, name: str) -> Path | None:
    """Файл карантина с таким именем: чужие пути сюда не проходят."""
    known = {str(path.relative_to(staging_dir)): path for path in quarantine.files(staging_dir)}
    return known.get(name)


def _gone(staging_dir: Path, name: str) -> tuple[str, str]:
    if name in quarantine.archives(staging_dir):
        return DONE, "файл уже разобран"
    return FAILED, "файла нет в карантине"


def _replay(path: Path, replayer: quarantine.Replayer) -> tuple[str, str]:
    result = replayer.replay(path)
    done = f"загружено {result['loaded']}, уже были загружены {result['known']}"
    if result["kept"]:
        return FAILED, f"{done}, не прошли снова {result['kept']}"
    return DONE, done


def _close(path: Path, why: str) -> tuple[str, str]:
    return DONE, f"закрыто записей: {quarantine.dismiss(path, why)}"


def _reopen(staging_dir: Path, name: str) -> tuple[str, str]:
    archive = quarantine.archives(staging_dir).get(name)
    returned = quarantine.reopen(archive) if archive else 0
    if returned:
        return DONE, f"возвращено записей: {returned}"
    if _path(staging_dir, name):
        return DONE, "файл уже в карантине"
    if archive:
        return FAILED, "в файле нет записей, закрытых без загрузки"
    return FAILED, "файл уже удалён, вернуть нечего"


def execute(
    cfg: Settings,
    build_replayer: Callable[[Settings], quarantine.Replayer] = quarantine.build_replayer,
) -> dict[str, int]:
    """Исполнить все ждущие просьбы → сколько сделано и сколько нет."""
    import psycopg2

    staging_dir = Path(cfg.staging_dir)
    summary = {DONE: 0, FAILED: 0}
    conn: Any = psycopg2.connect(libpq_dsn(cfg.postgres_dsn), connect_timeout=10)
    try:
        while True:
            with conn, conn.cursor() as cur:
                cur.execute(TAKE_SQL)
                row = cur.fetchone()
                if row is None:
                    return summary
                request_id, action, target, why, requested_by = row
                try:
                    path = _path(staging_dir, target)
                    if action == "reopen":
                        status, result = _reopen(staging_dir, target)
                    elif path is None:
                        status, result = _gone(staging_dir, target)
                    elif action == "close":
                        status, result = _close(path, why)
                    else:
                        # Новый на каждую просьбу: он помнит уже виденные покупки.
                        status, result = _replay(path, build_replayer(cfg))
                except Exception as exc:  # noqa: BLE001 — Registry или ClickHouse недоступны
                    log.exception("operation_failed", request_id=request_id, target=target)
                    status = FAILED
                    result = f"не выполнено — {type(exc).__name__}: {exc}"
                quarantine.report(staging_dir, cfg.postgres_dsn)
                cur.execute(FINISH_SQL, (status, result.replace("\x00", "\ufffd"), request_id))
            summary[status] += 1
            log.info(
                "operation_finished",
                request_id=request_id,
                action=action,
                target=target,
                requested_by=requested_by,
                status=status,
                result=result,
            )
    finally:
        conn.close()
