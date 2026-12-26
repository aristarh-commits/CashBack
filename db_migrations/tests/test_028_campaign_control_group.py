"""028: контрольная группа кампании и таблица измеренного эффекта."""

from __future__ import annotations

import uuid

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

CAMPAIGN = "11111111-2222-3333-4444-555555555555"


def _in_control(pg, campaign_id: str, user_id: str, share: float) -> bool:
    return pg.value("SELECT in_campaign_control(%s, %s, %s)", campaign_id, user_id, share)


def _gets(pg, user_id: str) -> set[str]:
    rows = pg.rows(
        "SELECT campaign_id::text FROM eligible_campaigns(%s, '5411', NULL, %s)", user_id, NOW
    )
    return {row[0] for row in rows}


def test_control_group_is_a_random_share_of_customers(pg):
    counts = pg.rows(
        """
        SELECT count(*) FILTER (WHERE in_campaign_control(%s, u, 0)),
               count(*) FILTER (WHERE in_campaign_control(%s, u, 0.10)),
               count(*) FILTER (WHERE in_campaign_control(%s, u, 0.50)),
               -- группы разных кампаний независимы: в обеих — 0.5 × 0.5
               count(*) FILTER (WHERE in_campaign_control(%s, u, 0.50)
                                  AND in_campaign_control(%s, u, 0.50)),
               -- большая доля включает меньшую
               count(*) FILTER (WHERE in_campaign_control(%s, u, 0.10)
                              AND NOT in_campaign_control(%s, u, 0.50))
          FROM (SELECT md5(n::text)::uuid AS u FROM generate_series(1, 20000) n) users
        """,
        *[CAMPAIGN] * 4,
        str(uuid.UUID(int=7)),
        *[CAMPAIGN] * 2,
    )
    [(none, tenth, half, both, outside)] = counts
    assert none == 0 and outside == 0
    assert tenth == pytest.approx(2000, abs=200)
    assert half == pytest.approx(10000, abs=350)
    assert both == pytest.approx(5000, abs=300)


def test_control_group_does_not_get_the_campaign(pg):
    measured = pg.campaign(control_share=0.5)
    everyone = pg.campaign()
    users = [pg.user() for _ in range(40)]
    control = {u for u in users if _in_control(pg, measured, u, 0.5)}
    assert 5 < len(control) < 35
    for user_id in users:
        expected = {everyone} if user_id in control else {everyone, measured}
        assert _gets(pg, user_id) == expected


@pytest.mark.parametrize("share", ["-0.01", "0.51"])
def test_share_is_bounded(pg, share):
    error = pg.error(
        "UPDATE cashback_campaigns SET control_share = %s WHERE campaign_id = %s",
        share,
        pg.campaign(),
    )
    assert error.diag.constraint_name == "ck_campaign_control_share"


def test_upgrade_downgrade_upgrade(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "027")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        with conn:
            pg.rows(
                "INSERT INTO cashback_campaigns (campaign_id, name, target_segment_ids, "
                "cashback_rate, budget_total, status, start_date, end_date, allowed_channels) "
                "VALUES (%s, 'old', '{}', 5, 1000, 'ACTIVE', %s, %s::timestamptz + interval "
                "'30 days', ARRAY['POS'])",
                CAMPAIGN,
                NOW,
                NOW,
            )
            pg.rows("INSERT INTO campaign_categories VALUES (%s, '5411')", CAMPAIGN)
            user_id = pg.user()

        def state() -> tuple:
            with conn:
                return (
                    _gets(pg, user_id),
                    pg.value("SELECT to_regclass('campaign_effects') IS NOT NULL"),
                    pg.value("SELECT count(*) FROM etl_stage_success WHERE stage = 'effect'"),
                )

        assert state() == ({CAMPAIGN}, False, 0)
        run_alembic(fresh_dsn, "upgrade", "head")
        assert state() == ({CAMPAIGN}, True, 1)  # работающая кампания — по-прежнему всем
        with conn:
            assert pg.value("SELECT control_share FROM cashback_campaigns") == 0
        run_alembic(fresh_dsn, "downgrade", "027")
        assert state() == ({CAMPAIGN}, False, 0)
        run_alembic(fresh_dsn, "upgrade", "head")
        assert state() == ({CAMPAIGN}, True, 1)
    finally:
        conn.close()
