"""Очистка staging: файлы, которые больше не понадобятся.

Каждый запуск DAG'а оставляет в staging файлы, и без очистки том однажды
заполнится, а ETL остановится. Через ``keep`` после последнего изменения
удаляются:

* пачки ``batch_*`` вместе с манифестом — если запуск зафиксировал offset'ы
  (``committed_at`` в манифесте), то есть всё, что в них было, уже загружено или
  отложено в карантин;
* ``resolved_*`` — разобранный карантин;
* ``rejected_*``, где одни повторные доставки: эти покупки уже загружены.

Неразобранный карантин не удаляется никогда. Пачки запусков, которые до конца
не дошли, — тоже: обычно следующий запуск читает те же сообщения заново, но если
ETL стоял дольше, чем Kafka их хранит, это единственная копия.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Optional

import structlog

from app import quarantine
from app.kafka_consumer import ExtractManifest

log = structlog.get_logger("etl.staging_cleanup")


def clean(staging_dir: Path, *, keep: timedelta, now: Optional[datetime] = None) -> dict[str, int]:
    """Удаляет старое; возвращает сводку (JSON — для XCom)."""
    cutoff = (now or datetime.now(UTC)) - keep

    def old(pattern: str) -> list[Path]:
        return [
            path
            for path in sorted(staging_dir.glob(f"dt=*/{pattern}"))
            if path.stat().st_mtime < cutoff.timestamp()
        ]

    done: list[Path] = [*old("resolved_*.jsonl"), *old("*.tmp")]
    for path in old("rejected_*.jsonl"):
        if all(quarantine.is_duplicate(entry) for entry in quarantine.read(path)):
            done.append(path)
    for path in old("manifest_*.json"):
        manifest = ExtractManifest.read(path)
        if manifest.committed_at is None:
            continue
        for name in manifest.files:
            # Только имя: том могли смонтировать в другом месте.
            batch = staging_dir / Path(name).parent.name / Path(name).name
            done += [batch, batch.with_suffix(".clean.parquet")]
        done.append(path)  # последним: прерванная очистка продолжит с него же

    deleted = 0
    for path in done:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
            deleted += 1
    for day in staging_dir.glob("dt=*"):
        if day.name < f"dt={cutoff:%Y-%m-%d}":
            with contextlib.suppress(OSError):  # не пуст
                day.rmdir()

    unfinished = len([p for p in old("batch_*.parquet") if not p.name.endswith(".clean.parquet")])
    if unfinished:
        log.warning("staging_unfinished_batches_kept", batches=unfinished)
    summary = {"deleted": deleted, "unfinished_batches_kept": unfinished}
    log.info("staging_cleaned", **summary)
    return summary
