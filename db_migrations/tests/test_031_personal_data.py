"""031: обезличивание — журнал остаётся, клиента в нём больше нет."""

from __future__ import annotations

import psycopg2
import pytest
from dbm_support import NOW, Pg, run_alembic

pytestmark = pytest.mark.integration

# Таблицы с номером клиента. Новая таблица с user_id должна попасть в один из
# списков: либо переезжает на новый номер, либо удаляется вместе с клиентом.
MOVED = {
    "cashback_accruals",
    "recommendations",
    "user_consents",
    "purchase_refunds",
    "ab_assignments",
    "erasure_requests",
}
DELETED = {"users", "user_segments", "user_category_exclusions", "accrual_refusals"}


def _request(pg, user_id: str) -> str:
    return pg.value(
        "INSERT INTO erasure_requests (user_id, reason, requested_by_email) "
        "VALUES (%s, 'заявление 12', 'admin@bank.ru') RETURNING request_id::text",
        user_id,
    )


def _anonymise(pg, request_id: str) -> bool:
    return pg.value("SELECT anonymise_customer(%s)", request_id)


def _pay(pg, user_id: str) -> None:
    pg.rows(
        "UPDATE cashback_accruals SET status = 'PAID', paid_at = now() WHERE user_id = %s", user_id
    )


def _dead_letter(pg, user_id: str, *, closed: bool, offset: int = 1) -> None:
    pg.rows(
        "INSERT INTO dead_letters (topic, partition_id, message_offset, message_at, source_topic,"
        " source, error, event) VALUES ('dlq', 0, %s, %s, 'transactions.raw', 's', 'e',"
        " jsonb_build_object('user_id', %s::text, 'transaction_id', 'tx-dead'))",
        offset,
        NOW,
        user_id,
    )
    if closed:
        pg.rows(
            "INSERT INTO dead_letters_closed (topic, partition_id, message_offset, message_at,"
            " outcome) VALUES ('dlq', 0, %s, %s, 'accrued')",
            offset,
            NOW,
        )


def test_every_table_with_a_customer_id_is_covered(pg):
    tables = {
        name
        for (name,) in pg.rows(
            "SELECT table_name FROM information_schema.columns "
            "JOIN information_schema.tables USING (table_schema, table_name) "
            "WHERE table_schema = 'public' AND column_name = 'user_id' "
            "AND table_type = 'BASE TABLE'"
        )
    }
    assert tables - {"admin_users"} == MOVED | DELETED


def test_the_ledger_stays_and_the_customer_is_gone(pg):
    campaign, user, other = pg.campaign(budget_spent=50), pg.user(rfm_score=4), pg.user()
    offer = pg.recommendation(user, campaign)
    pg.accrual(user, campaign, recommendation_id=offer)
    _pay(pg, user)
    tx = pg.value("SELECT transaction_id FROM cashback_accruals WHERE user_id = %s", user)
    pg.rows("INSERT INTO user_segments (user_id, segment_id) VALUES (%s, 3)", user)
    pg.rows(
        "INSERT INTO user_category_exclusions (user_id, mcc_code) VALUES (%s, '5812'), (%s, '5812')",
        user,
        other,
    )
    for uid in (user, other):
        pg.rows(
            "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at)"
            " VALUES (%s, %s, %s, 10, now())",
            f"rf-{uid}",
            tx,
            uid,
        )
        pg.rows(
            "INSERT INTO accrual_refusals (transaction_id, user_id, mcc_code, amount,"
            " transaction_at, reason) VALUES (%s, %s, '5411', 1, now(), 'offer_expired')",
            f"tx-{uid}",
            uid,
        )
    _dead_letter(pg, user, closed=True)
    _dead_letter(pg, other, closed=True, offset=2)
    experiment = pg.value(
        "INSERT INTO ab_experiments (name, target_metric, start_date) "
        "VALUES ('e', 'ctr', now()) RETURNING experiment_id::text"
    )
    variant = pg.value(
        "INSERT INTO ab_variants (experiment_id, name, traffic_weight, strategy_class) "
        "VALUES (%s, 'A', 1, 'S') RETURNING variant_id::text",
        experiment,
    )
    pg.rows(
        "INSERT INTO ab_assignments (user_id, experiment_id, variant_id) VALUES (%s, %s, %s)",
        user,
        experiment,
        variant,
    )
    cancelled = _request(pg, user)
    pg.rows(
        "UPDATE erasure_requests SET status = 'CANCELLED', finished_at = now() "
        "WHERE request_id = %s",
        cancelled,
    )
    before = pg.rows(
        "SELECT accrual_id, recommendation_id, cashback_amount, status FROM cashback_accruals"
    )

    assert _anonymise(pg, _request(pg, user)) is True

    [(new,)] = pg.rows("SELECT user_id::text FROM users WHERE anonymised_at IS NOT NULL")
    assert new != user
    assert pg.rows(
        "SELECT external_id, segment_id, rfm_score FROM users WHERE user_id = %s", new
    ) == [(f"anon-{new}", None, None)]
    assert before == pg.rows(
        "SELECT accrual_id, recommendation_id, cashback_amount, status FROM cashback_accruals"
    )
    for table in MOVED | DELETED:
        assert pg.value(f"SELECT count(*) FROM {table} WHERE user_id = %s", user) == 0, table
        moved = pg.value(f"SELECT count(*) FROM {table} WHERE user_id = %s", new)
        assert (moved > 0) is (table in MOVED | {"users"}), table
    assert pg.value("SELECT count(*) FROM dead_letters") == 1
    # Чужое не задето.
    for table in ("users", "user_consents", "purchase_refunds", "accrual_refusals"):
        assert pg.value(f"SELECT count(*) FROM {table} WHERE user_id = %s", other) == 1, table
    # Журнал запросов: исполненный и отменённый, номера клиента нет ни в одном.
    assert pg.rows("SELECT status, finished_at IS NOT NULL FROM erasure_requests ORDER BY 1") == [
        ("CANCELLED", True),
        ("DONE", True),
    ]


def test_waits_for_the_payout_and_for_operations(pg):
    campaign, user = pg.campaign(), pg.user()
    assert pg.value("SELECT erasure_waits_for(%s)", user) == []
    pg.accrual(user, campaign, recommendation_id=pg.recommendation(user, campaign))
    _dead_letter(pg, user, closed=False)
    request = _request(pg, user)
    assert pg.value("SELECT erasure_waits_for(%s)", user) == ["payout", "operations"]
    assert _anonymise(pg, request) is False
    _pay(pg, user)
    assert pg.value("SELECT erasure_waits_for(%s)", user) == ["operations"]
    assert _anonymise(pg, request) is False
    assert pg.value("SELECT count(*) FROM users WHERE user_id = %s", user) == 1

    pg.rows(
        "INSERT INTO unpaid_purchases (transaction_id, recommendation_id, amount, cashback,"
        " transaction_at) VALUES ('tx-lost', %s, 100, 5, now())",
        pg.recommendation(user, campaign),
    )
    pg.rows("DELETE FROM dead_letters")
    assert pg.value("SELECT erasure_waits_for(%s)", user) == ["operations"]
    pg.rows("UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'x'")
    assert _anonymise(pg, request) is True
    assert _anonymise(pg, request) is False  # второй раз исполнять нечего


def test_the_new_number_never_has_consent(pg):
    """Согласие вернули, пока запрос ждал: в охват кампаний номер не попадает."""
    user = pg.user()
    pg.accrual(user, pg.campaign())
    _pay(pg, user)
    assert _anonymise(pg, _request(pg, user)) is True
    assert pg.value("SELECT count(*) FROM consented_users") == 0
    assert pg.rows("SELECT status::text FROM user_consents ORDER BY created_at") == [
        ("GRANTED",),
        ("REVOKED",),
    ]


def test_one_open_request_per_customer(pg):
    user = pg.user()
    request = _request(pg, user)
    duplicate = pg.error(
        "INSERT INTO erasure_requests (user_id, reason, requested_by_email) VALUES (%s, 'x', 'x')",
        user,
    )
    assert duplicate.pgcode == "23505"
    pg.rows(
        "UPDATE erasure_requests SET status = 'CANCELLED', finished_at = now() "
        "WHERE request_id = %s",
        request,
    )
    assert _anonymise(pg, request) is False  # отменённый не исполняется
    _request(pg, user)


def test_consented_users_look_at_the_latest_consent(pg):
    granted = pg.user()
    pg.user(consent="REVOKED")
    pg.user(consent=None)
    revoked_later, granted_again = pg.user(), pg.user(consent="REVOKED")
    pg.consent(revoked_later, "REVOKED", NOW)
    pg.consent(granted_again, "GRANTED", NOW)
    pg.consent(granted, "REVOKED", NOW, consent_type="newsletter")
    assert {uid for (uid,) in pg.rows("SELECT user_id::text FROM consented_users")} == {
        granted,
        granted_again,
    }


def test_upgrade_downgrade_upgrade(fresh_dsn):
    def state() -> tuple[bool, bool]:
        conn = psycopg2.connect(fresh_dsn)
        try:
            [row] = Pg(conn).rows(
                "SELECT to_regclass('erasure_requests') IS NOT NULL, "
                "EXISTS (SELECT 1 FROM etl_stage_success WHERE stage = 'personal_data')"
            )
            return row
        finally:
            conn.close()

    run_alembic(fresh_dsn, "upgrade", "030")
    assert state() == (False, False)
    run_alembic(fresh_dsn, "upgrade", "031")
    assert state() == (True, True)
    run_alembic(fresh_dsn, "downgrade", "030")
    assert state() == (False, False)
    run_alembic(fresh_dsn, "upgrade", "head")
    assert state() == (True, True)
