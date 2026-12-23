"""012: запоздавшие покупки и outbox (остаток этапа C).

* ``active_until`` пишет триггер — только при ACTIVE → COMPLETED;
* ``eligible_campaigns``: кампания, доработавшая до ``end_date`` и завершённая
  планировщиком, платит за покупку, сделанную до ``end_date``; завершённая
  досрочно, с паузы, до миграции или архивная — нет; на текущий момент она не
  подходит никому;
* индекс принятых офферов — частичный, запрос listener-а идёт по нему;
* upgrade → downgrade → upgrade возвращает схему и функцию 011.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

_ELIGIBLE = "SELECT campaign_id::text FROM eligible_campaigns(%s, '5411', 1000, %s)"
_ACTIVE_UNTIL = "SELECT active_until FROM cashback_campaigns WHERE campaign_id = %s"


def _set_status(pg: Pg, campaign_id: str, status: str) -> None:
    pg.rows("UPDATE cashback_campaigns SET status = %s WHERE campaign_id = %s", status, campaign_id)


def _db_now(pg: Pg) -> datetime:
    return pg.value("SELECT now()")


def _ended_campaign(pg: Pg, **kw) -> tuple[str, datetime]:
    """Кампания, у которой ``end_date`` прошёл час назад, → (id, end_date)."""
    end = _db_now(pg) - timedelta(hours=1)
    return pg.campaign(start=end - timedelta(days=10), end=end, **kw), end


# ── active_until ─────────────────────────────────────────────────────────────
def test_active_until_is_the_moment_an_active_campaign_completed(pg):
    campaign_id = pg.campaign()
    assert pg.value(_ACTIVE_UNTIL, campaign_id) is None
    _set_status(pg, campaign_id, "PAUSED")
    _set_status(pg, campaign_id, "ACTIVE")
    assert pg.value(_ACTIVE_UNTIL, campaign_id) is None
    _set_status(pg, campaign_id, "COMPLETED")
    assert pg.value(_ACTIVE_UNTIL, campaign_id) == _db_now(pg)


def test_campaign_completed_from_pause_has_no_active_until(pg):
    campaign_id = pg.campaign()
    _set_status(pg, campaign_id, "PAUSED")
    _set_status(pg, campaign_id, "COMPLETED")
    assert pg.value(_ACTIVE_UNTIL, campaign_id) is None


# ── eligible_campaigns ───────────────────────────────────────────────────────
def test_campaign_completed_on_schedule_pays_for_purchases_before_its_end(pg):
    user_id = pg.user()
    campaign_id, end = _ended_campaign(pg)
    _set_status(pg, campaign_id, "COMPLETED")

    in_time = end - timedelta(seconds=1)
    assert pg.rows(_ELIGIBLE, user_id, in_time) == [(campaign_id,)]
    assert pg.rows(_ELIGIBLE, user_id, end) == []  # ровно end_date — уже нет
    assert pg.rows(_ELIGIBLE, user_id, _db_now(pg)) == []  # оффером не станет


def test_campaign_completed_early_does_not_pay(pg):
    user_id = pg.user()
    now = _db_now(pg)
    campaign_id = pg.campaign(start=now - timedelta(days=10), end=now + timedelta(days=1))
    _set_status(pg, campaign_id, "COMPLETED")
    assert pg.rows(_ELIGIBLE, user_id, now - timedelta(hours=1)) == []


def test_campaign_that_expired_on_pause_does_not_pay(pg):
    user_id = pg.user()
    campaign_id, end = _ended_campaign(pg)
    _set_status(pg, campaign_id, "PAUSED")
    _set_status(pg, campaign_id, "COMPLETED")
    assert pg.rows(_ELIGIBLE, user_id, end - timedelta(hours=1)) == []


def test_archived_after_completion_does_not_pay(pg):
    user_id = pg.user()
    campaign_id, end = _ended_campaign(pg)
    _set_status(pg, campaign_id, "COMPLETED")
    pg.rows("UPDATE cashback_campaigns SET archived_at = now() WHERE campaign_id = %s", campaign_id)
    assert pg.rows(_ELIGIBLE, user_id, end - timedelta(hours=1)) == []


# ── индекс и outbox ──────────────────────────────────────────────────────────
def test_accepted_offer_lookup_uses_the_partial_index(pg):
    definition = pg.value(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_recommendations_accepted'"
    )
    assert "(user_id, mcc_code, responded_at DESC)" in definition and "'ACCEPTED'" in definition
    pg.rows("SET LOCAL enable_seqscan = off")
    plan = "\n".join(
        line
        for (line,) in pg.rows(
            "EXPLAIN SELECT 1 FROM recommendations WHERE user_id = %s "
            "AND mcc_code = '5411'::bpchar AND response_status = 'ACCEPTED' "
            "AND date_trunc('second', responded_at) <= %s AND expires_at > %s "
            "ORDER BY responded_at DESC LIMIT 1",
            pg.user(),
            NOW,
            NOW,
        )
    )
    assert "ix_recommendations_accepted" in plan


def test_outbox_row_gets_an_id_and_a_time(pg):
    pg.rows(
        "INSERT INTO event_outbox (topic, event_key, payload) "
        "VALUES ('t', 'k', '{\"a\": \"1.00\"}'), ('t', 'k', '{}')"
    )
    rows = pg.rows("SELECT event_id, payload, created_at FROM event_outbox ORDER BY event_id")
    assert [payload for _, payload, _ in rows] == [{"a": "1.00"}, {}]
    assert rows[0][0] < rows[1][0]
    assert all(created == _db_now(pg) for *_, created in rows)


# ── вверх / вниз ─────────────────────────────────────────────────────────────
def _snapshot(dsn: str) -> list:
    conn = psycopg2.connect(dsn)
    try:
        pg = Pg(conn)
        return [
            pg.rows(
                "SELECT table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = 'public' ORDER BY 1, 2"
            ),
            pg.rows("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' ORDER BY 1"),
            pg.rows("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1"),
            # текст функции без отступов: 012 пишет тот же запрос заново
            pg.value(
                "SELECT regexp_replace(prosrc, '\\s+', ' ', 'g') FROM pg_proc "
                "WHERE proname = 'eligible_campaigns'"
            ),
        ]
    finally:
        conn.close()


def test_cycle_restores_011_and_leaves_completed_campaigns_as_they_were(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "011")
    before = _snapshot(fresh_dsn)
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        end = datetime.now(UTC) - timedelta(hours=1)
        user_id = pg.user()
        campaign_id = pg.campaign(start=end - timedelta(days=5), end=end, status="COMPLETED")
        conn.commit()
        run_alembic(fresh_dsn, "upgrade", "012")
        # Когда её завершили, неизвестно, — не платит, как и до миграции.
        assert pg.value(_ACTIVE_UNTIL, campaign_id) is None
        assert pg.rows(_ELIGIBLE, user_id, end - timedelta(minutes=1)) == []
        conn.commit()
    finally:
        conn.close()
    at_012 = _snapshot(fresh_dsn)
    assert at_012 != before

    run_alembic(fresh_dsn, "downgrade", "011")
    assert _snapshot(fresh_dsn) == before
    run_alembic(fresh_dsn, "upgrade", "head")
    assert _snapshot(fresh_dsn) == at_012
