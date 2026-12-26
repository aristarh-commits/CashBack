"""034: бюджет запущенной кампании только растёт, срок только отодвигается."""

from __future__ import annotations

import uuid

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration

ASK = """
INSERT INTO campaign_changes (campaign_id, budget_from, budget_to, end_from, end_to, requested_by)
SELECT campaign_id, budget_total, budget_total + %s,
       end_date, end_date + make_interval(days => %s), %s
  FROM cashback_campaigns WHERE campaign_id = %s
RETURNING change_id::text
"""
DECIDE = """
UPDATE campaign_changes SET status = %s, decided_by = %s, decided_at = now() WHERE change_id = %s
"""


def _employee(pg) -> str:
    return pg.value(
        "INSERT INTO admin_users (user_id, email, password_hash, full_name, role)"
        " VALUES (%s, %s, 'x', 'Сотрудник', 'MARKETER') RETURNING user_id::text",
        str(uuid.uuid4()),
        f"{uuid.uuid4().hex[:8]}@bank.ru",
    )


@pytest.mark.parametrize("more, days", [(None, None), (0, None), (-1, None), (None, 0), (100, -1)])
def test_only_more_and_only_later(pg, more, days):
    assert "ck_campaign_change_grows" in str(pg.error(ASK, more, days, None, pg.campaign()))


@pytest.mark.parametrize("more, days", [(100, None), (None, 5), (100, 5)])
def test_money_days_or_both(pg, more, days):
    assert pg.value(ASK, more, days, None, pg.campaign())


def test_one_change_waits_at_a_time(pg):
    campaign, asked, second = pg.campaign(), _employee(pg), _employee(pg)
    change = pg.value(ASK, 100, None, asked, campaign)
    assert "uq_campaign_change_pending" in str(pg.error(ASK, 200, None, asked, campaign))
    pg.value(ASK, 100, None, asked, pg.campaign())  # другой кампании это не мешает
    pg.rows(DECIDE, "REJECTED", second, change)
    pg.value(ASK, 200, None, asked, campaign)


def test_requester_cannot_approve_but_can_withdraw(pg):
    asked, second = _employee(pg), _employee(pg)
    change = pg.value(ASK, 100, None, asked, pg.campaign())
    assert "ck_campaign_change_two_people" in str(pg.error(DECIDE, "APPROVED", asked, change))
    pg.rows(DECIDE, "WITHDRAWN", asked, change)
    pg.rows(DECIDE, "APPROVED", second, pg.value(ASK, 100, None, asked, pg.campaign()))


def test_decision_has_its_time(pg):
    change = pg.value(ASK, 100, None, None, pg.campaign())
    undated = "UPDATE campaign_changes SET status = 'REJECTED' WHERE change_id = %s"
    assert "ck_campaign_change_decided" in str(pg.error(undated, change))


def test_deleted_employee_leaves_the_history(pg):
    asked, second = _employee(pg), _employee(pg)
    change = pg.value(ASK, 100, None, asked, pg.campaign())
    pg.rows(DECIDE, "APPROVED", second, change)
    pg.rows("DELETE FROM admin_users WHERE user_id IN (%s, %s)", asked, second)
    assert pg.rows(
        "SELECT status, requested_by, decided_by FROM campaign_changes WHERE change_id = %s", change
    ) == [("APPROVED", None, None)]


def test_downgrade_and_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    with psycopg2.connect(fresh_dsn) as conn:
        campaign = Pg(conn).campaign()
        Pg(conn).value(ASK, 100, None, None, campaign)
    run_alembic(fresh_dsn, "downgrade", "033")
    run_alembic(fresh_dsn, "upgrade", "head")
    with psycopg2.connect(fresh_dsn) as conn:
        assert Pg(conn).value("SELECT count(*) FROM cashback_campaigns") == 1
