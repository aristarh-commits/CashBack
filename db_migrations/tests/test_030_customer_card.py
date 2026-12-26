"""030: почему за покупку не заплатили — причины совпадают с eligible_campaigns."""

from __future__ import annotations

from datetime import timedelta

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration


def _refusals(pg, campaign_id: str, user_id: str, *, mcc="5411", amount=None, at=NOW) -> list[str]:
    return pg.value(
        "SELECT campaign_refusals(%s, %s, %s, %s, %s)", campaign_id, user_id, mcc, amount, at
    )


def _eligible(pg, campaign_id: str, user_id: str, *, mcc="5411", amount=None, at=NOW) -> bool:
    return pg.value(
        "SELECT EXISTS (SELECT 1 FROM eligible_campaigns(%s, %s, %s, %s) WHERE campaign_id = %s)",
        user_id,
        mcc,
        amount,
        at,
        campaign_id,
    )


DAY = timedelta(days=1)

# Каждое условие нарушено по одному: настройки кампании, клиента, покупки.
CASES = {
    "none": ({}, {}, {}, []),
    "paused": ({"status": "PAUSED"}, {}, {}, ["not_active"]),
    "completed_early": ({"status": "COMPLETED"}, {}, {}, ["not_active"]),
    "archived": ({"archived_at": NOW}, {}, {}, ["not_active"]),
    "before": ({"start": NOW + DAY}, {}, {}, ["not_started"]),
    "after": ({"end": NOW}, {}, {}, ["ended"]),
    "category": ({}, {}, {"mcc": "5812"}, ["category"]),
    "no_categories": ({"mccs": {}}, {}, {}, ["category"]),
    "campaign_minimum": ({"min_amount": 500}, {}, {"amount": 499}, ["amount"]),
    "category_minimum": ({"mccs": {"5411": 100}}, {}, {"amount": 99}, ["amount"]),
    "category_minimum_wins": (
        {"min_amount": 500, "mccs": {"5411": 100}},
        {},
        {"amount": 100},
        [],
    ),
    "segment": ({"segments": [7]}, {}, {}, ["segment"]),
    "segment_unknown": ({"segments": [3]}, {"segment_id": None}, {}, ["segment"]),
    "consent_missing": ({}, {"consent": None}, {}, ["consent"]),
    "consent_revoked": ({}, {"consent": "REVOKED"}, {}, ["consent"]),
    "rfm_unknown": ({"rfm_min": 1}, {}, {}, ["rfm"]),
    "rfm_low": ({"rfm_min": 4}, {"rfm_score": 3}, {}, ["rfm"]),
    "rfm_high": ({"rfm_max": 2}, {"rfm_score": 3}, {}, ["rfm"]),
    "budget": ({"budget_total": 10, "budget_spent": 10}, {}, {}, ["budget"]),
    "several": (
        {"status": "PAUSED", "segments": [7]},
        {"consent": "REVOKED"},
        {},
        ["not_active", "segment", "consent"],
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_refusals_name_what_eligible_campaigns_rejects(pg, case):
    campaign_args, user_args, purchase, expected = CASES[case]
    campaign, user = pg.campaign(**campaign_args), pg.user(**user_args)
    assert _refusals(pg, campaign, user, **purchase) == expected
    assert _eligible(pg, campaign, user, **purchase) is (expected == [])


def test_control_group_is_named(pg):
    campaign = pg.campaign(control_share=0.5)
    users = [pg.user() for _ in range(40)]
    named = {user: _refusals(pg, campaign, user) for user in users}
    assert {tuple(causes) for causes in named.values()} == {(), ("control_group",)}
    assert all(_eligible(pg, campaign, user) is (causes == []) for user, causes in named.items())


def test_limits_count_the_day_and_the_month_of_the_purchase(pg):
    daily, monthly = pg.campaign(daily_limit=50), pg.campaign(max_month=50)
    user = pg.user()
    pg.accrual(user, daily, cashback=50)
    pg.accrual(user, monthly, cashback=50)
    assert _refusals(pg, daily, user) == ["daily_limit"]
    assert _refusals(pg, monthly, user) == ["monthly_cap"]
    for campaign, later in ((daily, NOW + DAY), (monthly, NOW + 20 * DAY)):
        assert not _eligible(pg, campaign, user)
        assert _refusals(pg, campaign, user, at=later) == []
        assert _eligible(pg, campaign, user, at=later)


def test_campaign_as_a_whole_needs_no_category(pg):
    campaign = pg.campaign(mccs={"5812": 1000}, min_amount=500)
    user = pg.user()
    assert _refusals(pg, campaign, user, mcc=None) == []
    assert _refusals(pg, pg.campaign(mccs={}), user, mcc=None) == ["category"]


def test_downgrade_disables_support_accounts(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    conn.autocommit = True
    try:
        pg = Pg(conn)
        insert = "INSERT INTO admin_users (email, password_hash, full_name, role) VALUES (%s, 'x', 'n', %s)"
        pg.rows(insert, "s@bank.ru", "SUPPORT")
        pg.rows(insert, "m@bank.ru", "MARKETER")
        run_alembic(fresh_dsn, "downgrade", "029")
        assert pg.rows(
            "SELECT email, role::text, is_active FROM admin_users "
            "WHERE email IN ('s@bank.ru', 'm@bank.ru') ORDER BY email"
        ) == [("m@bank.ru", "MARKETER", True), ("s@bank.ru", "ANALYST", False)]
        assert pg.value("SELECT to_regclass('accrual_refusals')") is None
        pg.rows(
            "INSERT INTO admin_users (email, password_hash, full_name) VALUES ('d@bank.ru', 'x', 'n')"
        )
        assert pg.value("SELECT role::text FROM admin_users WHERE email = 'd@bank.ru'") == "ANALYST"
        run_alembic(fresh_dsn, "upgrade", "head")
        pg.rows(insert, "s2@bank.ru", "SUPPORT")
    finally:
        conn.close()
