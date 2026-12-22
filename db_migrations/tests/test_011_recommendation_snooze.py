"""011: срок SNOOZE в БД (B52).

* бэкфил: у строк в SNOOZE ``snoozed_until`` = отклик + 3 дня (без отклика —
  от ``generated_at``), у остальных — NULL;
* частичные индексы выборки «показать снова» и sweep'а EXPIRED;
* upgrade → downgrade → upgrade возвращает схему 010 и не трогает статусы.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import psycopg2
import pytest
from dbm_support import run_alembic

pytestmark = pytest.mark.integration

RESPONDED = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GENERATED = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def _query(dsn: str, sql: str, *params):
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params or None)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def _recommendation(dsn: str, status: str, *, responded_at: datetime | None) -> str:
    user_id, campaign_id, rec_id = (str(uuid.uuid4()) for _ in range(3))
    _query(dsn, "INSERT INTO users (user_id, external_id) VALUES (%s, %s)", user_id, f"t_{user_id}")
    _query(
        dsn,
        "INSERT INTO cashback_campaigns (campaign_id, name, cashback_rate, "
        "budget_total, status, start_date, end_date) VALUES "
        "(%s, 'c', 5, 1000, 'ACTIVE', now(), now() + interval '30 days')",
        campaign_id,
    )
    _query(
        dsn,
        "INSERT INTO recommendations (recommendation_id, user_id, campaign_id, "
        "mcc_code, model_score, generated_at, response_status, responded_at, "
        "expires_at) VALUES (%s, %s, %s, '5411', 0.5, %s, %s, %s, %s)",
        rec_id,
        user_id,
        campaign_id,
        GENERATED,
        status,
        responded_at,
        GENERATED + timedelta(days=7),
    )
    return rec_id


def _snoozed_until(dsn: str, rec_id: str):
    return _query(
        dsn, "SELECT snoozed_until FROM recommendations " "WHERE recommendation_id = %s", rec_id
    )[0][0]


def test_backfill_sets_due_time_only_for_snoozed_rows(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "010")
    snoozed = _recommendation(fresh_dsn, "SNOOZE", responded_at=RESPONDED)
    snoozed_no_reply_time = _recommendation(fresh_dsn, "SNOOZE", responded_at=None)
    pending = _recommendation(fresh_dsn, "PENDING", responded_at=None)
    accepted = _recommendation(fresh_dsn, "ACCEPTED", responded_at=RESPONDED)

    run_alembic(fresh_dsn, "upgrade", "011")
    assert _snoozed_until(fresh_dsn, snoozed) == RESPONDED + timedelta(days=3)
    assert _snoozed_until(fresh_dsn, snoozed_no_reply_time) == GENERATED + timedelta(days=3)
    assert _snoozed_until(fresh_dsn, pending) is None
    assert _snoozed_until(fresh_dsn, accepted) is None


def test_lifecycle_indexes_are_partial(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "011")
    defs = dict(
        _query(
            fresh_dsn,
            "SELECT indexname, indexdef FROM pg_indexes WHERE "
            "indexname IN ('ix_recommendations_snoozed', "
            "'ix_recommendations_open_expiry')",
        )
    )
    assert "(user_id, snoozed_until)" in defs["ix_recommendations_snoozed"]
    assert "'SNOOZE'" in defs["ix_recommendations_snoozed"]
    assert "(expires_at)" in defs["ix_recommendations_open_expiry"]
    assert "'PENDING'" in defs["ix_recommendations_open_expiry"]


def test_cycle_restores_010_schema_and_keeps_statuses(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "010")
    rec_id = _recommendation(fresh_dsn, "SNOOZE", responded_at=RESPONDED)
    columns_010 = _query(
        fresh_dsn,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'recommendations' "
        "ORDER BY column_name",
    )
    run_alembic(fresh_dsn, "upgrade", "011")
    run_alembic(fresh_dsn, "downgrade", "010")
    assert (
        _query(
            fresh_dsn,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'recommendations' "
            "ORDER BY column_name",
        )
        == columns_010
    )
    assert (
        _query(
            fresh_dsn,
            "SELECT indexname FROM pg_indexes WHERE indexname IN "
            "('ix_recommendations_snoozed', "
            "'ix_recommendations_open_expiry')",
        )
        == []
    )
    assert _query(
        fresh_dsn,
        "SELECT response_status::text FROM recommendations " "WHERE recommendation_id = %s",
        rec_id,
    ) == [("SNOOZE",)]
    run_alembic(fresh_dsn, "upgrade", "head")
    assert _query(fresh_dsn, "SELECT version_num FROM alembic_version") == [("011",)]
    assert _snoozed_until(fresh_dsn, rec_id) == RESPONDED + timedelta(days=3)
