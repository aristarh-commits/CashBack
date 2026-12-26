"""История Airflow: какие журналы удаляются и что неполная очистка видна.

База — настоящая, в смоуке (scripts/k8s-smoke.sh): Airflow ставится только в образ.
"""

from __future__ import annotations

import os
import sys
import types
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app import airflow_history

NOW = datetime(2026, 12, 25, 2, 0, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)


def _log(root: Path, name: str, days_old: float) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    stamp = (NOW - timedelta(days=days_old)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def test_old_logs_go_with_their_folders_and_fresh_ones_stay(tmp_path):
    old = _log(tmp_path, "dag_id=a/run_id=1/task_id=t/attempt=1.log", 31)
    fresh = _log(tmp_path, "dag_id=a/run_id=2/task_id=t/attempt=1.log", 29)
    _log(tmp_path, "dag_id=gone/run_id=1/task_id=t/attempt=1.log", 400)
    today = _log(tmp_path, "scheduler/2026-12-25/dag.py.log", 0)
    (tmp_path / "scheduler/latest").symlink_to(today.parent)
    new_run = tmp_path / "dag_id=a/run_id=3"  # задача только начинается
    new_run.mkdir()

    assert airflow_history.clean_logs(tmp_path, CUTOFF) == 2

    assert not old.parents[1].exists() and not (tmp_path / "dag_id=gone").exists()
    assert fresh.exists() and today.exists() and new_run.exists()
    assert (tmp_path / "scheduler/latest").is_symlink()
    assert airflow_history.clean_logs(tmp_path, CUTOFF) == 0


@pytest.fixture
def airflow(monkeypatch, tmp_path):
    """Заглушка Airflow: ``left`` — сколько старых строк останется в базе."""
    world = types.SimpleNamespace(left=0, cleaned=[], runs=[300, 20], executed=[])

    class Session:
        def execute(self, statement, params=None):
            sql = str(statement)
            world.executed.append((sql, params))
            if sql.lstrip().startswith("DELETE"):
                return types.SimpleNamespace(rowcount=7)
            value = world.left if "task_instance" in sql else world.runs.pop(0)
            return types.SimpleNamespace(scalar_one=lambda: value)

    @contextmanager
    def create_session():
        yield Session()

    modules = {
        "airflow": {},
        "airflow.configuration": {
            "conf": types.SimpleNamespace(get=lambda section, key: str(tmp_path))
        },
        "airflow.utils": {"timezone": types.SimpleNamespace(coerce_datetime=lambda v: v)},
        "airflow.utils.db_cleanup": {"run_cleanup": lambda **kw: world.cleaned.append(kw)},
        "airflow.utils.session": {"create_session": create_session},
        "sqlalchemy": {"text": lambda sql: sql},
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    return world


def test_runs_and_logs_older_than_the_limit_are_deleted_for_good(airflow, tmp_path):
    _log(tmp_path, "dag_id=a/run_id=1/attempt=1.log", 31)

    summary = airflow_history.clean(keep=timedelta(days=30), now=NOW)

    assert summary == {"log_files": 1, "runs": 280, "events": 7}
    [asked] = airflow.cleaned
    # Без вопроса в консоли и без копии удалённого в соседних таблицах.
    assert asked == {
        "clean_before_timestamp": CUTOFF,
        "table_names": airflow_history.RUN_TABLES,
        "confirm": False,
        "skip_archive": True,
    }
    # Сами DAG'и и действия людей — не история запусков.
    assert not {"dag", "log"} & set(airflow_history.RUN_TABLES)


def test_rows_left_behind_fail_the_stage(airflow):
    """Airflow о своей ошибке только пишет в журнал и молча идёт дальше."""
    airflow.left = 12
    with pytest.raises(RuntimeError, match="осталось старых строк: 12"):
        airflow_history.clean(keep=timedelta(days=30), now=NOW)
