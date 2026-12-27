"""037: за принятое предложение платят и тому, кто перестал подходить под кампанию."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic
from test_030_customer_card import CASES

pytestmark = pytest.mark.integration

# Кого кампания выбирает: проверяется, когда предлагают, а не когда платят.
TARGETING = {"segment", "rfm", "control_group"}


def _campaigns(pg, function: str, user_id: str, *, mcc="5411", amount=None, at=NOW) -> list:
    return pg.rows(f"SELECT * FROM {function}(%s, %s, %s, %s)", user_id, mcc, amount, at)


def _refusals(pg, campaign_id: str, user_id: str, *, mcc="5411", amount=None, at=NOW) -> list[str]:
    return pg.value(
        "SELECT payable_refusals(%s, %s, %s, %s, %s)", campaign_id, user_id, mcc, amount, at
    )


@pytest.mark.parametrize("case", CASES)
def test_only_the_targeting_is_not_asked_again(pg, case):
    campaign_args, user_args, purchase, causes = CASES[case]
    campaign, user = pg.campaign(**campaign_args), pg.user(**user_args)
    left = [cause for cause in causes if cause not in TARGETING]

    assert _refusals(pg, campaign, user, **purchase) == left
    assert len(_campaigns(pg, "payable_campaigns", user, **purchase)) == (left == [])
    assert len(_campaigns(pg, "eligible_campaigns", user, **purchase)) == (causes == [])


def test_the_control_group_is_paid_what_it_accepted(pg):
    campaign = pg.campaign(control_share=0.5)
    users = [pg.user() for _ in range(40)]
    offered = [user for user in users if _campaigns(pg, "eligible_campaigns", user)]
    assert 0 < len(offered) < 40
    assert all(_campaigns(pg, "payable_campaigns", user) for user in users)
    assert all(_refusals(pg, campaign, user) == [] for user in users)


def test_limits_still_stop_the_payment(pg):
    daily, monthly = pg.campaign(daily_limit=50), pg.campaign(max_month=50)
    user = pg.user()
    pg.accrual(user, daily, cashback=50)
    pg.accrual(user, monthly, cashback=50)
    assert _campaigns(pg, "payable_campaigns", user) == []
    assert _refusals(pg, daily, user) == ["daily_limit"]
    assert _refusals(pg, monthly, user) == ["monthly_cap"]


def test_offers_go_to_the_payable_campaigns_that_target_the_customer(pg):
    """Предложить можно только то, за что заплатят, — и строки те же самые."""
    user = pg.user(segment_id=5, rfm_score=3)
    fits = {
        pg.campaign(segments=[5], rfm_min=3, rate=7),
        pg.campaign(daily_limit=100, max_month=70, min_amount=10),
    }
    pg.campaign(segments=[6])
    pg.campaign(rfm_min=4)
    payable = _campaigns(pg, "payable_campaigns", user, amount=500)
    assert len(payable) == 4
    eligible = _campaigns(pg, "eligible_campaigns", user, amount=500)
    assert {str(row[0]) for row in eligible} == fits
    assert sorted(eligible) == sorted(row[:-1] for row in payable if row[-1])
    assert [row[2] for row in eligible] == [7, 5]  # сначала лучшая ставка


@pytest.mark.parametrize("function", ["payable_campaigns", "eligible_campaigns"])
def test_postgres_inlines_the_functions(pg, function):
    """Выдача зовёт eligible_campaigns на каждую категорию: вызов внутри вызова
    не должен читать все кампании заново."""
    plan = "\n".join(
        row[0]
        for row in pg.rows(
            f"EXPLAIN SELECT * FROM {function}(%s, '5411', NULL, %s)", pg.user(), NOW
        )
    )
    assert "Function Scan" not in plan, plan
    assert "cashback_campaigns" in plan, plan


def test_downgrade_asks_everything_in_one_function_again(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "037")
    run_alembic(fresh_dsn, "downgrade", "036")
    with psycopg2.connect(fresh_dsn) as conn:
        pg = Pg(conn)
        assert pg.value("SELECT count(*) FROM pg_proc WHERE proname LIKE 'payable%%'") == 0
        campaign = pg.campaign(segments=[5], rfm_min=3)
        assert _campaigns(pg, "eligible_campaigns", pg.user(segment_id=5, rfm_score=2)) == []
        assert _campaigns(pg, "eligible_campaigns", pg.user(segment_id=6, rfm_score=3)) == []
        (row,) = _campaigns(pg, "eligible_campaigns", pg.user(segment_id=5, rfm_score=3))
        assert str(row[0]) == campaign
    run_alembic(fresh_dsn, "upgrade", "head")
