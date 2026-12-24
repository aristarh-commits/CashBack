"""Очистка staging: удаляется только то, что загружено или разобрано."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app import quarantine
from app.jsonl import write_jsonl
from app.kafka_consumer import ExtractManifest
from app.staging_cleanup import clean

NOW = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)
KEEP = timedelta(days=30)
DUPLICATE = {"rule": quarantine.DUPLICATE_RULE, "reason": "duplicate", "record": {}}
REJECTED = {"rule": "R3_mcc_iso18245", "reason": "не прошла", "record": {}}


class Staging:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _age(self, path: Path, days: float) -> Path:
        at = (NOW - timedelta(days=days)).timestamp()
        os.utime(path, (at, at))
        return path

    def _path(self, name: str, days: float) -> Path:
        day = self.root / f"dt={NOW - timedelta(days=days):%Y-%m-%d}"
        day.mkdir(parents=True, exist_ok=True)
        return day / name

    def touch(self, name: str, days: float) -> Path:
        path = self._path(name, days)
        path.touch()
        return self._age(path, days)

    def jsonl(self, name: str, days: float, *entries: dict) -> Path:
        return self._age(write_jsonl(self._path(name, days), list(entries)), days)

    def run(self, name: str, days: float, *, committed: bool = True, mount: str = "") -> list[Path]:
        """Файлы одного запуска; ``mount`` — где том был смонтирован тогда."""
        raw = self.touch(f"batch_{name}.parquet", days)
        cleansed = self.touch(f"batch_{name}.clean.parquet", days)
        listed = f"{mount}/{raw.parent.name}/{raw.name}" if mount else str(raw)
        manifest = ExtractManifest("t", "g", {0: 1}, [listed])
        manifest.committed_at = "2026-01-01T02:10:00+00:00" if committed else None
        path = self._path(f"manifest_{name}.json", days)
        manifest.write(path)
        return [raw, cleansed, self._age(path, days)]

    def files(self) -> set[Path]:
        return {path for path in self.root.rglob("*") if path.is_file()}


@pytest.fixture
def staging(tmp_path) -> Staging:
    return Staging(tmp_path / "staging")


def test_loaded_and_resolved_files_go_after_the_retention(staging):
    loaded = staging.run("a", 31)
    moved = staging.run("b", 40, mount="/data/old-mount")
    resolved = staging.jsonl("resolved_rejected_a.jsonl", 31, REJECTED)
    repeats = staging.jsonl("rejected_a.jsonl", 31, DUPLICATE, DUPLICATE)
    torn = staging.touch("rejected_c.jsonl.tmp", 31)
    recent = {
        *staging.run("c", 29),
        staging.jsonl("resolved_rejected_c.jsonl", 29, REJECTED),
        staging.jsonl("rejected_c.jsonl", 29, DUPLICATE),
    }

    summary = clean(staging.root, keep=KEEP, now=NOW)

    assert staging.files() == recent
    assert summary == {
        "deleted": len({*loaded, *moved, resolved, repeats, torn}),
        "unfinished_batches_kept": 0,
    }
    # Опустевшие дни тоже убраны.
    assert {p.name for p in staging.root.iterdir()} == {"dt=2026-11-24"}


def test_what_nobody_dealt_with_stays_forever(staging):
    kept = {
        staging.jsonl("rejected_a.jsonl", 400, REJECTED),
        staging.jsonl("rejected_b.jsonl", 400, DUPLICATE, REJECTED),
        staging.jsonl("ch_rejected_a.jsonl", 400, {"code": 6, "error": "e", "record": {}}),
        staging.jsonl("dead_letter_a.jsonl", 400, {"offset": 1, "value": "AA==", "error": "e"}),
    }
    assert clean(staging.root, keep=KEEP, now=NOW)["deleted"] == 0
    assert staging.files() == kept


def test_batches_of_a_run_that_did_not_finish_stay(staging):
    """Если ETL стоял дольше срока хранения Kafka, другой копии покупок нет."""
    kept = {
        *staging.run("failed", 60, committed=False),
        staging.touch("batch_orphan.parquet", 60),  # упал сам extract: манифеста нет
    }
    staging.run("ok", 60)

    summary = clean(staging.root, keep=KEEP, now=NOW)

    assert staging.files() == kept
    assert summary == {"deleted": 3, "unfinished_batches_kept": 2}


def test_manifest_of_an_older_version_counts_as_unfinished(staging):
    files = staging.run("old", 60)
    text = files[-1].read_text(encoding="utf-8")
    assert '"committed_at"' in text
    lines = [line for line in text.splitlines() if "committed_at" not in line]
    lines[-2] = lines[-2].rstrip(",")
    files[-1].write_text("\n".join(lines), encoding="utf-8")
    staging._age(files[-1], 60)

    assert clean(staging.root, keep=KEEP, now=NOW)["deleted"] == 0
    assert staging.files() == set(files)


def test_interrupted_cleanup_is_finished_next_time(staging):
    raw, _cleansed, _manifest = staging.run("a", 31)
    raw.unlink()
    assert clean(staging.root, keep=KEEP, now=NOW)["deleted"] == 2
    assert staging.files() == set()


def test_empty_volume(tmp_path):
    assert clean(tmp_path / "нет", keep=KEEP) == {"deleted": 0, "unfinished_batches_kept": 0}
