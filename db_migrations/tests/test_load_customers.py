"""scripts/load_customers.sql: клиенты и согласия банка — настоящим psql, как в инструкции."""

from __future__ import annotations

import subprocess
import uuid

import psycopg2
import pytest
from dbm_support import NOW, REPO, Pg, run_alembic

pytestmark = pytest.mark.integration

HEADER = "user_id,external_id,segment_id,consent,consent_document"
FIRST, SECOND = (str(uuid.UUID(int=n)) for n in (1, 2))


@pytest.fixture()
def bank(fresh_dsn):
    """(соединение, загрузка CSV) на схеме head."""
    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    conn.autocommit = True

    def load(*lines: str, header: str = HEADER) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["psql", fresh_dsn, "-X", "-f", str(REPO / "scripts" / "load_customers.sql")],
            input="\n".join([header, *lines, ""]),
            capture_output=True,
            text=True,
            timeout=60,
        )

    yield Pg(conn), load
    conn.close()


def _users(pg):
    return pg.rows("SELECT user_id::text, external_id, segment_id FROM users ORDER BY user_id")


def _consents(pg, user_id):
    return pg.rows(
        "SELECT status::text, document_version FROM user_consents "
        "WHERE user_id = %s ORDER BY created_at",
        user_id,
    )


def test_loaded_customer_is_entitled_to_cashback(bank):
    pg, load = bank
    done = load(f"{FIRST},A-1,7,GRANTED,2026-01", f"{SECOND},A-2,,,")
    assert done.returncode == 0, done.stderr
    assert _users(pg) == [(FIRST, "A-1", 7), (SECOND, "A-2", None)]

    pg.campaign()
    entitled = "SELECT count(*) FROM eligible_campaigns(%s, '5411', 1000, %s)"
    assert pg.value(entitled, FIRST, NOW) == 1
    assert pg.value(entitled, SECOND, NOW) == 0  # согласия нет


def test_repeated_load_changes_only_the_differences(bank):
    pg, load = bank
    same = f"{SECOND},A-2,5,GRANTED,2026-01"
    load(f"{FIRST},A-1,7,GRANTED,2026-01", same)
    before = pg.value("SELECT updated_at FROM users WHERE user_id = %s", SECOND)

    # Отзыв согласия и новый сегмент у первого; второй не изменился.
    assert load(f"{FIRST},A-1,8,REVOKED,2026-01", same).returncode == 0
    assert _users(pg) == [(FIRST, "A-1", 8), (SECOND, "A-2", 5)]
    assert _consents(pg, FIRST) == [("GRANTED", "2026-01"), ("REVOKED", "2026-01")]
    assert _consents(pg, SECOND) == [("GRANTED", "2026-01")]
    assert pg.value("SELECT updated_at FROM users WHERE user_id = %s", SECOND) == before

    # Пустое согласие — «не менять», а кого в файле нет, того загрузка не трогает.
    assert load(f"{FIRST},A-1,8,,").returncode == 0
    assert _consents(pg, FIRST)[-1] == ("REVOKED", "2026-01")
    assert len(_users(pg)) == 2


def test_consent_is_not_returned_while_the_customer_waits_for_erasure(bank):
    pg, load = bank
    line = f"{FIRST},A-1,7,GRANTED,2026-01"
    load(line)
    # Запрос администратора: согласие отозвано, клиент ждёт обезличивания.
    pg.rows(
        "INSERT INTO erasure_requests (user_id, reason, requested_by_email) VALUES (%s, 'x', 'a@b')",
        FIRST,
    )
    pg.rows(
        "INSERT INTO user_consents (user_id, consent_type, status, document_version) "
        "VALUES (%s, 'personalised_cashback', 'REVOKED', 'обезличивание')",
        FIRST,
    )

    done = load(line)
    assert done.returncode == 0 and "ждут обезличивания" in done.stdout, done.stderr
    assert _consents(pg, FIRST)[-1] == ("REVOKED", "обезличивание")

    # Запрос отменили — согласие снова приходит из выгрузки банка.
    pg.rows("UPDATE erasure_requests SET status = 'CANCELLED', finished_at = now()")
    assert load(line).returncode == 0
    assert _consents(pg, FIRST)[-1] == ("GRANTED", "2026-01")


@pytest.mark.parametrize(
    ("line", "header", "error"),
    [
        ("not-a-uuid,A-9,7,GRANTED,2026-01", HEADER, "invalid input syntax for type uuid"),
        (f"{SECOND},A-9,11,GRANTED,2026-01", HEADER, "segment_id_check"),
        (f"{SECOND},A-9,7,GRANTED,", HEADER, "consent_needs_a_document"),
        (f"{SECOND},A-1,7,GRANTED,2026-01", HEADER, "external_id"),  # номер уже занят
        (
            f"{SECOND},7,A-9,GRANTED,2026-01",
            HEADER.replace("external_id,segment_id", "segment_id,external_id"),
            "column name mismatch",
        ),
    ],
)
def test_a_bad_file_is_refused_as_a_whole(bank, line, header, error):
    pg, load = bank
    load(f"{FIRST},A-1,7,GRANTED,2026-01")
    good = f"{uuid.uuid4()},A-3,7,GRANTED,2026-01"
    done = load(good, line, header=header)
    assert done.returncode != 0 and error in done.stderr
    assert _users(pg) == [(FIRST, "A-1", 7)]
