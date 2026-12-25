"""helm/cashback/files/postgres-backup.sh: копия и восстановление на настоящем Postgres.

Нужны программы сервера (initdb, pg_dump): в образе задания они есть, здесь — из
установленного пакета postgresql.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

import psycopg2
import pytest
from dbm_support import REPO, Databases, Pg, run_alembic

pytestmark = pytest.mark.integration

SCRIPT = REPO / "helm" / "cashback" / "files" / "postgres-backup.sh"
ROOT = os.geteuid() == 0  # initdb от root не работает


@pytest.fixture(scope="module")
def pg_bin() -> str:
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"), key=lambda p: int(p.parts[-3]))
    path = str(found[-1]) if found else shutil.which("initdb")
    if path is None:
        pytest.skip("Postgres server programs are not installed")
    return str(Path(path).parent)


class Stand:
    def __init__(self, dsn: str, pg_bin: str, root: Path) -> None:
        self.dsn, self._bin, self.root = dsn, pg_bin, root
        self.backups, self._work = root / "backups", root / "work"
        self._script = root / "postgres-backup.sh"
        shutil.copy(SCRIPT, self._script)
        for path in (self.backups, self._work):
            path.mkdir()
        self._own()

    def _own(self) -> None:
        for path in (self.root, *self.root.iterdir()):
            if ROOT:
                shutil.chown(path, "postgres", "postgres")

    def run(self, action: str, *, path: str = "", **env: str) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["sh", str(self._script), action],
            env={
                "PATH": f"{path}{self._bin}:/usr/bin:/bin",
                # Как в Secret'е сервисов: с драйвером в схеме.
                "POSTGRES_DSN": self.dsn.replace("postgresql://", "postgresql+asyncpg://"),
                "BACKUP_DIR": str(self.backups),
                "WORK_DIR": str(self._work),
                **env,
            },
            capture_output=True,
            text=True,
            timeout=120,
            user="postgres" if ROOT else None,
        )
        assert not any(self._work.iterdir())  # временный сервер убран
        return proc

    def files(self) -> list[str]:
        return sorted(p.name for p in self.backups.iterdir())


@pytest.fixture()
def stand(fresh_dsn, pg_bin):
    run_alembic(fresh_dsn, "upgrade", "head")
    # Не tmp_path: в его каталог пользователь postgres не войдёт.
    with tempfile.TemporaryDirectory(prefix="pgbackup-") as root:
        yield Stand(fresh_dsn, pg_bin, Path(root))


@pytest.fixture()
def pg(stand):
    conn = psycopg2.connect(stand.dsn)
    conn.autocommit = True
    yield Pg(conn)
    conn.close()


def _mark(pg):
    return pg.rows("SELECT succeeded_at, file, size_bytes FROM postgres_backup")


def test_copy_of_a_live_database_restores_identical(stand, pg, server_dsn):
    pg.rows("INSERT INTO users (external_id) SELECT 'before-' || g FROM generate_series(1, 500) g")
    stop = threading.Event()

    def _services_keep_writing() -> None:
        conn = psycopg2.connect(stand.dsn)
        conn.autocommit = True
        with conn.cursor() as cur:
            while not stop.is_set():
                cur.execute("INSERT INTO users (external_id) VALUES (gen_random_uuid()::text)")
        conn.close()

    writer = threading.Thread(target=_services_keep_writing)
    writer.start()
    try:
        started = datetime.now(UTC).replace(microsecond=0)
        done = stand.run("backup")
    finally:
        stop.set()
        writer.join()
    assert done.returncode == 0, done.stdout + done.stderr

    contents, dump = stand.files()
    [(at, file, size)] = _mark(pg)
    assert (file, size) == (dump, (stand.backups / dump).stat().st_size)
    assert started <= at <= datetime.now(UTC)

    dbs = Databases(server_dsn)
    try:
        name = dbs.create().rsplit("/", 1)[1]
        done = stand.run("restore", RESTORE_DB=name)
        assert done.returncode == 0, done.stdout + done.stderr
        conn = psycopg2.connect(stand.dsn.rsplit("/", 1)[0] + "/" + name)
        copied = Pg(conn).value("SELECT count(*) FROM users")
        conn.close()
        assert 500 <= copied < pg.value("SELECT count(*) FROM users")

        again = stand.run("restore", RESTORE_DB=name)  # поверх данных — нельзя
        assert again.returncode != 0
        assert "not empty" in again.stderr
    finally:
        dbs.drop_all()


def test_copy_that_lost_a_row_is_thrown_away(stand, pg):
    pg.rows("INSERT INTO users (external_id) VALUES ('a'), ('b')")
    # pg_restore, который «потерял» строку: снаружи всё прошло успешно.
    broken = stand.root / "bin"
    broken.mkdir()
    (broken / "pg_restore").write_text(
        "#!/bin/sh\n"
        f'"{stand._bin}/pg_restore" "$@" || exit 1\n'
        'for arg in "$@"; do case "$arg" in --dbname=*) db=${arg#--dbname=} ;; esac; done\n'
        'psql "$db" -Xqc "DELETE FROM users WHERE external_id = \'b\'"\n'
    )
    for path in (broken, broken / "pg_restore"):
        path.chmod(0o755)

    done = stand.run("backup", path=f"{broken}:")
    assert done.returncode != 0
    assert "differ from the original" in done.stderr
    assert "users 2" in done.stderr and "users 1" in done.stderr
    assert stand.files() == []
    assert _mark(pg) == [(None, None, None)]  # отсчёт для алерта пошёл


def test_old_copies_go_only_after_a_new_one_is_verified(stand, pg):
    month_ago = datetime.now(UTC).timestamp() - 30 * 86400
    for name in ("cashback-20260101T010000Z.dump", "cashback-20260101T010000Z.contents", "notes"):
        path = stand.backups / name
        path.write_text("")
        os.utime(path, (month_ago, month_ago))
        if ROOT:
            shutil.chown(path, "postgres", "postgres")

    failed = stand.run("backup", POSTGRES_DSN=stand.dsn.rsplit("/", 1)[0] + "/no_such_database")
    assert failed.returncode != 0
    assert len(stand.files()) == 3

    assert stand.run("backup").returncode == 0
    contents, dump, notes = stand.files()
    assert "20260101" not in contents + dump
    assert notes == "notes"  # чужой файл на томе не трогаем
