"""032: запуск подтверждает второй сотрудник, вход — с одноразовым кодом."""

from __future__ import annotations

import uuid

import psycopg2
import pytest
from dbm_support import Pg, run_alembic

pytestmark = pytest.mark.integration


def _employee(pg) -> str:
    return pg.value(
        "INSERT INTO admin_users (user_id, email, password_hash, full_name, role)"
        " VALUES (%s, %s, 'x', 'Сотрудник', 'MARKETER') RETURNING user_id::text",
        str(uuid.uuid4()),
        f"{uuid.uuid4().hex[:8]}@bank.ru",
    )


def _draft(pg, **people) -> str:
    campaign = pg.campaign(status="DRAFT")
    for column, user_id in people.items():
        pg.rows(
            f"UPDATE cashback_campaigns SET {column} = %s WHERE campaign_id = %s",
            user_id,
            campaign,
        )
    return campaign


APPROVE = "UPDATE cashback_campaigns SET approved_by = %s WHERE campaign_id = %s"


def test_author_and_submitter_cannot_approve(pg):
    author, submitter, second = _employee(pg), _employee(pg), _employee(pg)
    campaign = _draft(pg, created_by=author, submitted_by=submitter)
    for person in (author, submitter):
        assert "ck_campaign_two_people" in str(pg.error(APPROVE, person, campaign))
    pg.rows(APPROVE, second, campaign)


def test_campaign_without_a_known_author_can_be_approved(pg):
    """Автор прежней кампании неизвестен или его учётки уже нет."""
    pg.rows(APPROVE, _employee(pg), _draft(pg))


def test_deleted_employee_leaves_the_campaign(pg):
    author, second = _employee(pg), _employee(pg)
    campaign = _draft(pg, created_by=author, submitted_by=author, approved_by=second)
    pg.rows("DELETE FROM admin_users WHERE user_id IN (%s, %s)", author, second)
    assert pg.rows(
        "SELECT created_by, submitted_by, approved_by FROM cashback_campaigns"
        " WHERE campaign_id = %s",
        campaign,
    ) == [(None, None, None)]


def test_code_is_not_confirmed_without_a_secret(pg):
    employee = _employee(pg)
    confirm = "UPDATE admin_users SET totp_confirmed_at = now() WHERE user_id = %s"
    assert "ck_admin_user_code" in str(pg.error(confirm, employee))
    pg.rows("UPDATE admin_users SET totp_secret = 's' WHERE user_id = %s", employee)
    pg.rows(confirm, employee)


def test_downgrade_and_upgrade_keep_campaigns_and_employees(fresh_dsn):
    run_alembic(fresh_dsn, "upgrade", "head")
    conn = psycopg2.connect(fresh_dsn)
    try:
        pg = Pg(conn)
        with conn:
            author, second = _employee(pg), _employee(pg)
            campaign = _draft(pg, created_by=author, submitted_by=author, approved_by=second)
        run_alembic(fresh_dsn, "downgrade", "031")
        run_alembic(fresh_dsn, "upgrade", "head")
        with conn:
            assert pg.rows(
                "SELECT created_by::text, approved_by FROM cashback_campaigns"
                " WHERE campaign_id = %s",
                campaign,
            ) == [(author, None)]
    finally:
        conn.close()
