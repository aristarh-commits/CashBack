"""024: отмена ошибочного закрытия на странице «Операции».

* журнал принимает ``reopen``, причина для него не нужна;
* отменить можно только последнее закрытие цели и только пока с ней ничего не
  сделали: не начислили, не нашли другую покупку по тому же офферу;
* downgrade не теряет журнал и завершает ждущие отмены; upgrade → снова работает.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

ASK = (
    "INSERT INTO operation_requests (object, action, target, reason, requested_by_email, status, "
    "result, finished_at) VALUES (%s, %s, %s, %s, 'admin@bank.ru', %s, %s, %s)"
)
AT = datetime(2026, 12, 20, 10, 0, 0, 123000, tzinfo=UTC)
AT_MS = int(AT.timestamp() * 1000)
REOPENABLE = "SELECT object, target FROM operation_requests_reopenable ORDER BY object, target"


def _closed(pg, object_: str, target: str, at=AT) -> None:
    pg.rows(ASK, object_, "close", target, "ошибка", "DONE", "закрыто", at)


def _offer(pg) -> tuple[str, str, str]:
    uid, cid = pg.user(), pg.campaign()
    rid = pg.value(
        "INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score, "
        "response_status, expires_at) VALUES (%s, %s, '5411', 0.9, 'ACCEPTED', "
        "now() + interval '7 days') RETURNING recommendation_id::text",
        uid,
        cid,
    )
    return uid, cid, rid


def _finding(pg, rid: str, *, dismissed: bool) -> str:
    tx = f"tx-{uuid.uuid4().hex}"
    pg.rows(
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback, "
        "transaction_at, dismissed_at, dismiss_reason) VALUES (%s, %s, 100, 5, %s, %s, %s)",
        tx,
        rid,
        AT,
        AT if dismissed else None,
        "ошибка" if dismissed else None,
    )
    return tx


def test_a_reopening_is_an_action_without_a_reason(pg):
    pg.rows(ASK, "quarantine", "reopen", "f", None, "PENDING", None, None)
    refused = pg.error(ASK, "quarantine", "reopen", "g", "зачем", "PENDING", None, None)
    assert isinstance(refused, psycopg2.errors.CheckViolation)
    refused = pg.error(ASK, "quarantine", "undo", "g", None, "PENDING", None, None)
    assert isinstance(refused, psycopg2.errors.CheckViolation)


def test_a_closed_finding_can_be_returned_until_its_offer_is_used(pg):
    uid, cid, rid = _offer(pg)
    tx = _finding(pg, rid, dismissed=True)
    assert pg.rows(REOPENABLE) == []  # закрыли не на странице: в журнале записи нет
    _closed(pg, "unpaid", tx)
    assert pg.rows(REOPENABLE) == [("unpaid", tx)]

    # Сверка нашла по этому офферу другую покупку: открытой может быть одна.
    other = _finding(pg, rid, dismissed=False)
    assert pg.rows(REOPENABLE) == []
    pg.rows("DELETE FROM unpaid_purchases WHERE transaction_id = %s", other)
    assert pg.rows(REOPENABLE) == [("unpaid", tx)]

    pg.rows(
        "INSERT INTO cashback_accruals (user_id, campaign_id, transaction_id, mcc_code, "
        "transaction_amount, cashback_amount, recommendation_id) "
        "VALUES (%s, %s, 'tx-other', '5411', 100, 5, %s)",
        uid,
        cid,
        rid,
    )
    assert pg.rows(REOPENABLE) == []


def test_only_a_manually_closed_letter_can_be_returned(pg):
    for offset, outcome, reason in ((1, "dismissed", "мусор"), (2, "accrued", None)):
        pg.rows(
            "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at, "
            "source_topic, source, error) VALUES ('dlq', 0, %s, %s, 'transactions.raw', 's', 'e')",
            offset,
            AT,
        )
        pg.rows(
            "INSERT INTO dead_letters_closed (topic, partition_id, message_offset, message_at, "
            "outcome, reason) VALUES ('dlq', 0, %s, %s, %s, %s)",
            offset,
            AT,
            outcome,
            reason,
        )
        _closed(pg, "dead_letter", f"0:{offset}@{AT_MS}")
    assert pg.rows(REOPENABLE) == [("dead_letter", f"0:1@{AT_MS}")]


def test_only_the_last_closing_of_a_file_can_be_cancelled(pg):
    hour = timedelta(hours=1)
    _closed(pg, "quarantine", "f")
    _closed(pg, "quarantine", "g")
    pg.rows(ASK, "quarantine", "reopen", "f", None, "DONE", "возвращено", AT + hour)
    # Неудачная отмена ничего не изменила: попросить можно ещё раз.
    pg.rows(ASK, "quarantine", "reopen", "g", None, "FAILED", "нет", AT + hour)
    assert pg.rows(REOPENABLE) == [("quarantine", "g")]
    _closed(pg, "quarantine", "f", AT + 2 * hour)
    assert pg.rows(REOPENABLE) == [("quarantine", "f"), ("quarantine", "g")]


def test_upgrade_downgrade_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "024")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        pg.rows(ASK, "quarantine", "reopen", "waits", None, "PENDING", None, None)
        pg.rows(ASK, "quarantine", "reopen", "done", None, "DONE", "ок", AT)
        conn.commit()
        run_alembic(fresh_dsn, "downgrade", "023")
        assert pg.rows("SELECT target, status FROM operation_requests ORDER BY target") == [
            ("done", "DONE"),
            ("waits", "FAILED"),
        ]
        refused = pg.error(ASK, "quarantine", "reopen", "new", None, "PENDING", None, None)
        assert isinstance(refused, psycopg2.errors.CheckViolation)
        conn.rollback()
        run_alembic(fresh_dsn, "upgrade", "024")
        pg.rows(ASK, "quarantine", "reopen", "new", None, "PENDING", None, None)
        conn.commit()
    finally:
        conn.close()
