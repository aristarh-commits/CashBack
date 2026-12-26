"""``migrate.py`` — точка входа образа db-migrations (Job и initContainer чарта)."""

from __future__ import annotations

import ssl
import subprocess
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote, urlsplit

import psycopg2
import pytest
from dbm_support import MIGRATIONS_DIR, REPO, alembic_env, run_alembic

sys.path.insert(0, str(MIGRATIONS_DIR))
import migrate  # noqa: E402

CLICKHOUSE_SQL = REPO / "infrastructure" / "clickhouse" / "migrations"


def run_migrate(dsn: str, command: str, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "migrate.py", command],
        cwd=MIGRATIONS_DIR,
        env={**alembic_env(dsn), "CLICKHOUSE_HOST": "", "MIGRATE_TIMEOUT_SECONDS": "1", **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def _revision(dsn: str) -> str:
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT version_num FROM alembic_version")
            return cur.fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql+asyncpg://u:p%40ss@db:5432/x",
        "postgresql://u:p%40ss@db:5432/x",
        "postgres://u:p%40ss@db:5432/x",
    ],
)
def test_service_dsn_becomes_psycopg2(dsn):
    assert migrate.psycopg2_url(dsn) == "postgresql+psycopg2://u:p%40ss@db:5432/x"


# Файлы применяются при каждом выкате: повтор не должен падать.
REPEATABLE = ("CREATE TABLE IF NOT EXISTS", "CREATE OR REPLACE VIEW")


def test_sql_files_split_into_statements():
    # В комментарии 003 есть «;» — это не граница оператора.
    for path in sorted(CLICKHOUSE_SQL.glob("*.sql")):
        statements = migrate.sql_statements(path.read_text(encoding="utf-8"))
        assert statements, path.name
        for statement in statements:
            assert statement.startswith(REPEATABLE), (path.name, statement)


@pytest.mark.integration
def test_wait_holds_until_the_schema_is_there(fresh_dsn):
    waiting = run_migrate(fresh_dsn, "wait")
    assert waiting.returncode != 0
    assert "жду миграций" in waiting.stdout

    # DSN — как у сервисов: с драйвером asyncpg.
    done = run_migrate(fresh_dsn.replace("postgresql://", "postgresql+asyncpg://"), "upgrade")
    assert done.returncode == 0, done.stdout + done.stderr
    assert run_migrate(fresh_dsn, "wait").returncode == 0
    assert run_migrate(fresh_dsn, "upgrade").returncode == 0  # повтор безвреден


@pytest.mark.integration
def test_behind_by_one_revision_still_waits(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "010")
    assert run_migrate(fresh_dsn, "wait").returncode != 0


@pytest.mark.integration
def test_newer_database_is_left_alone(fresh_dsn):
    """Откат релиза: образ старше схемы не должен ни падать, ни трогать её."""
    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    with conn, conn.cursor() as cur:
        cur.execute("UPDATE alembic_version SET version_num = '999_future'")
    conn.close()
    assert run_migrate(fresh_dsn, "wait").returncode == 0
    upgrade = run_migrate(fresh_dsn, "upgrade")
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr
    assert _revision(fresh_dsn) == "999_future"


@pytest.mark.integration
def test_parallel_upgrades_queue_up(fresh_dsn):
    results: list[subprocess.CompletedProcess] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                run_migrate(fresh_dsn, "upgrade", MIGRATE_TIMEOUT_SECONDS="60")
            )
        )
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [r.returncode for r in results] == [0, 0, 0], [r.stderr[-500:] for r in results]


@pytest.mark.integration
def test_password_with_url_special_characters(fresh_dsn):
    """«%» закодированного пароля ломал ConfigParser alembic."""
    role, password = f"r_{uuid.uuid4().hex[:8]}", "p@ss/w%rd:1#"
    conn = psycopg2.connect(fresh_dsn)
    conn.autocommit = True
    parts = urlsplit(fresh_dsn)
    dsn = parts._replace(
        netloc=f"{role}:{quote(password, safe='')}@{parts.hostname}:{parts.port or 5432}"
    ).geturl()
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE ROLE {role} LOGIN SUPERUSER PASSWORD %s", (password,))
        done = run_migrate(dsn, "upgrade")
        assert done.returncode == 0, done.stdout + done.stderr
    finally:
        with conn.cursor() as cur:
            cur.execute(f"REASSIGN OWNED BY {role} TO CURRENT_USER")
            cur.execute(f"DROP OWNED BY {role}")
            cur.execute(f"DROP ROLE {role}")
        conn.close()


@pytest.fixture
def certificate(tmp_path):
    """Самоподписанный сертификат для localhost: он же — свой центр сертификации."""
    cert, key = tmp_path / "tls.crt", tmp_path / "tls.key"
    command = "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost"
    names = ["-addext", "subjectAltName=DNS:localhost", "-out", str(cert), "-keyout", str(key)]
    subprocess.run([*command.split(), *names], check=True, capture_output=True)
    return cert, key


def test_clickhouse_certificate_is_checked(certificate, monkeypatch, capsys):
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("CLICKHOUSE_HOST", "localhost")
    monkeypatch.setenv("CLICKHOUSE_HTTP_PORT", str(server.server_port))
    monkeypatch.setenv("CLICKHOUSE_SECURE", "true")
    try:
        assert migrate.clickhouse_answers() is False  # публичные центры его не подписывали
    finally:
        server.shutdown()
    assert "CERTIFICATE_VERIFY_FAILED" in capsys.readouterr().out


@pytest.mark.integration
@pytest.mark.parametrize("secure", [False, True], ids=["http", "https"])
def test_clickhouse_gets_one_statement_per_request(fresh_dsn, certificate, secure):
    seen: list[tuple[str, str, str]] = []
    exists = secure  # по одному разу: базу создаёт миграция и база уже есть

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — имя задаёт http.server
            query = self.rfile.read(int(self.headers["Content-Length"])).decode()
            seen.append((self.path, self.headers["X-ClickHouse-User"], query))
            self.send_response(200)
            self.end_headers()
            if query.startswith("EXISTS"):
                self.wfile.write(b"1\n" if exists else b"0\n")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    tls = {}
    if secure:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*certificate)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        tls = {"CLICKHOUSE_SECURE": "true", "TLS_CA_FILE": str(certificate[0])}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = run_migrate(
            fresh_dsn,
            "upgrade",
            CLICKHOUSE_HOST="localhost" if secure else "127.0.0.1",
            CLICKHOUSE_HTTP_PORT=str(server.server_port),
            CLICKHOUSE_USER="etl",
            CLICKHOUSE_DB="bank",
            **tls,
        )
    finally:
        server.shutdown()
    assert done.returncode == 0, done.stdout + done.stderr
    assert {user for _, user, _ in seen} == {"etl"}
    queries = [q for _, _, q in seen]
    assert queries[:2] == ["SELECT 1", "EXISTS DATABASE bank"]
    # Управляемый ClickHouse запрещает CREATE DATABASE, даже с IF NOT EXISTS.
    assert ("CREATE DATABASE bank" in queries) is not exists
    created = [(path, q) for path, _, q in seen if q.startswith(REPEATABLE)]
    assert [q for _, q in created] == [
        statement
        for path in sorted(CLICKHOUSE_SQL.glob("*.sql"))
        for statement in migrate.sql_statements(path.read_text(encoding="utf-8"))
    ]
    assert {path for path, _ in created} == {"/?database=bank"}
