"""Ночная сверка на настоящих ClickHouse и Postgres (схема — миграции до head).

Находка — ровно то, что оплатил бы движок начислений: каждый случай ниже —
отдельный клиент со своими офферами и покупками.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
import pytest
import structlog
from app import quarantine, reconcile, stages

from tests.integration.test_real_pipeline import (  # noqa: F401
    POSTGRES,
    ch,
    needs_clickhouse,
)
from tests.integration.test_real_pipeline import consent as consented

DB_MIGRATIONS = Path(__file__).resolve().parents[4] / "db_migrations"
pytestmark = [
    pytest.mark.integration,
    needs_clickhouse,
    pytest.mark.skipif(not POSTGRES, reason="ETL_IT_POSTGRES_DSN is not set"),
]

NOW = datetime(2026, 5, 20, 2, 0, tzinfo=UTC)  # DAG стартует в 02:00
LOOKBACK, SETTLE = timedelta(days=30), timedelta(hours=1)


class World:
    """Кампании, офферы, покупки одного теста."""

    def __init__(self, pg, ch, dsn: str) -> None:
        self.pg, self.ch, self.dsn = pg, ch, dsn

    def sql(self, sql: str, *params):
        with self.pg.cursor() as cur:
            cur.execute(sql, params or None)
            return cur.fetchall() if cur.description else []

    def campaign(self, *, budget=100_000, daily_limit=None, min_amount=None, **kw) -> str:
        [(campaign_id,)] = self.sql(
            """
            INSERT INTO cashback_campaigns (name, target_segment_ids, cashback_rate, budget_total,
                daily_limit, status, start_date, end_date, allowed_channels)
            VALUES ('it', '{}', 5, %s, %s, %s, %s, %s, ARRAY['IN_APP'])
            RETURNING campaign_id::text""",
            budget,
            daily_limit,
            kw.get("status", "ACTIVE"),
            NOW - timedelta(days=60),
            kw.get("end", NOW + timedelta(days=60)),
        )
        self.sql(
            "UPDATE cashback_campaigns SET max_cashback_per_purchase = %s, "
            "max_cashback_per_month = %s, rfm_min = %s WHERE campaign_id = %s",
            kw.get("max_purchase"),
            kw.get("max_month"),
            kw.get("rfm_min"),
            campaign_id,
        )
        self.sql(
            "INSERT INTO campaign_categories (campaign_id, mcc_code, min_transaction_amount) "
            "VALUES (%s, '5411', %s)",
            campaign_id,
            min_amount,
        )
        return campaign_id

    def user(self, consent: str = "GRANTED") -> str:
        user_id = str(uuid.uuid4())
        self.sql("INSERT INTO users (user_id, external_id) VALUES (%s, %s)", user_id, user_id)
        self.sql(
            "INSERT INTO user_consents (user_id, consent_type, status, document_version) "
            "VALUES (%s, 'personalised_cashback', %s, 'v1')",
            user_id,
            consent,
        )
        if consent == "GRANTED":  # как их переносит personal_data
            consented(self.ch, user_id)
        return user_id

    def offer(self, user_id: str, campaign_id: str, at: datetime, **kw) -> str:
        [(offer_id,)] = self.sql(
            """
            INSERT INTO recommendations (user_id, campaign_id, mcc_code, model_score,
                response_status, generated_at, responded_at, expires_at)
            VALUES (%s, %s, '5411', 0.9, %s, %s, %s, %s) RETURNING recommendation_id::text""",
            user_id,
            campaign_id,
            kw.get("status", "ACCEPTED"),
            at - timedelta(minutes=5),
            at,
            kw.get("expires", at + timedelta(days=7)),
        )
        return offer_id

    def purchase(self, user_id: str, at: datetime, amount: str = "1000.00", mcc="5411") -> str:
        transaction_id = f"tx-{uuid.uuid4()}"
        self.ch.insert(
            "transactions_raw",
            [
                [
                    transaction_id,
                    uuid.UUID(user_id),
                    int(at.timestamp()),
                    Decimal(amount),
                    "RUB",
                    mcc,
                    "POS",
                ]
            ],
            column_names=[
                "transaction_id",
                "user_id",
                "transaction_date",
                "amount",
                "currency",
                "mcc_code",
                "channel",
            ],
        )
        return transaction_id

    def pay(
        self,
        user_id: str,
        campaign_id: str,
        offer_id: str | None,
        tx: str,
        amount=50,
        at=NOW - timedelta(days=1),
    ):
        self.sql(
            """
            INSERT INTO cashback_accruals (user_id, campaign_id, recommendation_id,
                transaction_id, mcc_code, transaction_amount, cashback_amount, accrued_at)
            VALUES (%s, %s, %s, %s, '5411', 1000, %s, %s)""",
            user_id,
            campaign_id,
            offer_id,
            tx,
            amount,
            at,
        )
        self.sql(
            "UPDATE cashback_campaigns SET budget_spent = budget_spent + %s WHERE campaign_id = %s",
            amount,
            campaign_id,
        )

    def reconcile(self, **kw) -> dict:
        kw = {"lookback": LOOKBACK, "settle": SETTLE, "now": NOW, **kw}
        return reconcile.find_unpaid_purchases(self.ch, self.dsn, **kw)

    def open(self) -> dict[str, tuple[str, Decimal]]:
        return {
            tx: (offer, cashback)
            for tx, offer, cashback in self.sql(
                "SELECT transaction_id, recommendation_id::text, cashback FROM unpaid_purchases_open"
            )
        }


@pytest.fixture(scope="module")
def migrated_template():
    """БД на alembic head; тесты копируют её (CREATE DATABASE … TEMPLATE)."""
    name = f"etl_tpl_{uuid.uuid4().hex[:10]}"
    admin = psycopg2.connect(POSTGRES)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    try:
        dsn = urlsplit(POSTGRES)._replace(path=f"/{name}").geturl()
        done = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=DB_MIGRATIONS,
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "POSTGRES_DSN": dsn},
        )
        assert done.returncode == 0, done.stdout + done.stderr
        yield admin, name
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


@pytest.fixture
def world(migrated_template, ch):  # noqa: F811
    admin, template = migrated_template
    name = f"etl_it_{uuid.uuid4().hex[:10]}"
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    dsn = urlsplit(POSTGRES)._replace(path=f"/{name}").geturl()
    pg = psycopg2.connect(dsn)
    pg.autocommit = True
    try:
        # DSN сервисов — с драйвером SQLAlchemy, как в .env.
        yield World(pg, ch, dsn.replace("postgresql://", "postgresql+asyncpg://", 1))
    finally:
        pg.close()
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_quarantine_numbers_follow_the_files(world, tmp_path, monkeypatch, capsys):
    """Отчёт DAG'а и команды: в Postgres — то, что сейчас ждёт разбора."""
    day = tmp_path / "dt=2026-05-19"
    day.mkdir()
    entry = json.dumps({"rule": "R3_mcc_iso18245", "reason": "r", "record": {}}) + "\n"
    (day / "rejected_a.jsonl").write_text(entry * 2, encoding="utf-8")
    monkeypatch.setenv("STAGING_DIR", str(tmp_path))
    monkeypatch.setenv("POSTGRES_DSN", world.dsn)

    def numbers() -> dict[str, int]:
        return dict(world.sql("SELECT kind, entries FROM etl_quarantine_open"))

    def listed() -> list[tuple]:
        return world.sql("SELECT file, kind, entries, reasons FROM etl_quarantine_files")

    quarantine.report(tmp_path, world.dsn)
    assert listed() == [
        (
            "dt=2026-05-19/rejected_a.jsonl",
            "rejected",
            2,
            [{"text": "R3_mcc_iso18245: r", "count": 2}],
        )
    ]
    assert numbers() == {"dead_letter": 0, "rejected": 2, "ch_rejected": 0}

    file, why = "dt=2026-05-19/rejected_a.jsonl", "источник пришлёт заново"
    close = ["close", file, "--reason", why, "--by", "ivanov"]
    try:
        assert quarantine.main(close) == 0
    finally:
        structlog.reset_defaults()  # main() направляет журнал в stderr
    assert numbers() == {"dead_letter": 0, "rejected": 0, "ch_rejected": 0} and listed() == []
    out = capsys.readouterr().out
    assert "Алерт" not in out and "журнал" not in out
    # Журнал страницы: кто закрыл командой, и закрытие ещё можно отменить.
    row = ("close", "DONE", "закрыто записей: 2", why, None, "ivanov (командой)")
    assert world.sql(
        "SELECT r.action, r.status, r.result, r.reason, r.requested_by, r.requested_by_email "
        "FROM operation_requests r JOIN operation_requests_reopenable USING (request_id) "
        "WHERE r.target = %s",
        file,
    ) == [row]


def test_a_stage_notes_its_last_success(world):
    def noted() -> dict[str, bool]:
        return dict(
            world.sql(
                "SELECT stage, succeeded_at > now() - interval '1 day' FROM etl_stage_success"
            )
        )

    assert set(noted()) == set(stages.STAGES)  # строки создала миграция
    world.sql("UPDATE etl_stage_success SET succeeded_at = now() - interval '3 days'")
    stages.succeeded("load", world.dsn)
    assert noted() == {stage: stage == "load" for stage in stages.STAGES}


def test_finds_exactly_the_purchases_the_engine_would_pay(world):
    w, cid = world, world.campaign(min_amount=500)
    day = NOW - timedelta(days=3)

    # Находка: ключ Redis пропал, обе покупки не оплачены — платят за первую.
    lost = w.user()
    lost_offer = w.offer(lost, cid, day)
    w.offer(lost, cid, day + timedelta(minutes=30), status="DECLINED")  # не в счёт
    w.purchase(lost, day + timedelta(hours=1), amount="499.99")  # ниже минимума
    w.purchase(lost, day + timedelta(hours=5))
    first = w.purchase(lost, day + timedelta(hours=2), amount="2000.00")

    # Находка: в секунду принятия (ClickHouse хранит время без микросекунд).
    edge = w.user()
    edge_offer = w.offer(edge, cid, day + timedelta(microseconds=900_000))
    same_second = w.purchase(edge, day)

    # Два оффера: покупка — по последнему принятому, старый ей не платит.
    two = w.user()
    w.offer(two, cid, day)
    newer = w.offer(two, cid, day + timedelta(hours=1))
    by_newer = w.purchase(two, day + timedelta(hours=2))

    # Находка: клиент принял предложение и перестал подходить по RFM (037).
    left = w.user()
    left_offer = w.offer(left, w.campaign(rfm_min=3), day)
    after_leaving = w.purchase(left, day + timedelta(hours=1))

    # Не находки.
    paid = w.user()
    paid_offer = w.offer(paid, cid, day)
    w.pay(paid, cid, paid_offer, w.purchase(paid, day + timedelta(hours=1)))
    w.purchase(paid, day + timedelta(hours=2))  # оффер уже оплачен
    by_other = w.user()  # покупку оплатил другой оффер, этот — последний принятый
    earlier = w.offer(by_other, cid, day)
    w.offer(by_other, cid, day + timedelta(minutes=1))
    w.pay(by_other, cid, earlier, w.purchase(by_other, day + timedelta(hours=1)))
    outside = w.user()
    w.offer(outside, cid, day, expires=day + timedelta(hours=3))
    w.purchase(outside, day - timedelta(seconds=1))
    w.purchase(outside, day + timedelta(hours=3))  # ровно expires_at
    w.purchase(outside, day + timedelta(hours=1), mcc="5812")
    declined = w.user()
    w.offer(declined, cid, day, status="DECLINED")
    w.purchase(declined, day + timedelta(hours=1))
    revoked = w.user(consent="REVOKED")
    w.offer(revoked, cid, day)
    w.purchase(revoked, day + timedelta(hours=1))
    paused = w.user()
    w.offer(paused, w.campaign(status="PAUSED"), day)
    w.purchase(paused, day + timedelta(hours=1))
    w.purchase(w.user(), day)  # клиент без офферов

    summary = w.reconcile()

    assert w.open() == {
        first: (lost_offer, Decimal("100.00")),
        same_second: (edge_offer, Decimal("50.00")),
        by_newer: (newer, Decimal("50.00")),
        after_leaving: (left_offer, Decimal("50.00")),
    }
    assert summary["found"] == summary["open"] == 4
    assert summary["cashback"] == "250.00"
    # lost, edge, two, left, by_other, outside, revoked, paused;
    # у оплаченного и отклонённого нечего искать
    assert summary["pairs"] == 8
    # Сверка ничего не платит.
    assert w.sql("SELECT count(*) FROM cashback_accruals") == [(2,)]


def test_returned_purchases(world):
    """Вернули целиком — находки нет, и открытая закрывается сама; частично —
    положена часть кэшбэка. Чужой возврат ничего не меняет."""

    def refund(tx: str, user_id: str, amount: str) -> None:
        world.sql(
            "INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at)"
            " VALUES (%s, %s, %s, %s, now())",
            f"rf-{uuid.uuid4()}",
            tx,
            user_id,
            amount,
        )

    campaign = world.campaign()
    at = NOW - timedelta(days=2)
    bought = {}
    for case in ("fully", "partly", "foreign", "later"):
        user = world.user()
        world.offer(user, campaign, at - timedelta(hours=1))
        bought[case] = (world.purchase(user, at), user)
    for part in ("400", "600"):
        refund(*bought["fully"], part)
    refund(*bought["partly"], "250")
    refund(bought["foreign"][0], bought["partly"][1], "1000")

    world.reconcile()
    assert {tx: cashback for tx, (_, cashback) in world.open().items()} == {
        bought["partly"][0]: Decimal("37.50"),
        bought["foreign"][0]: Decimal("50.00"),
        bought["later"][0]: Decimal("50.00"),
    }
    refund(*bought["later"], "1000")
    assert bought["later"][0] not in world.open()


def test_rerun_payment_and_dismissal(world):
    w, cid = world, world.campaign()
    day = NOW - timedelta(days=3)
    user_id = w.user()
    offer = w.offer(user_id, cid, day)
    first = w.purchase(user_id, day + timedelta(hours=1))
    second = w.purchase(user_id, day + timedelta(hours=2))

    assert w.reconcile()["found"] == 1
    again = w.reconcile()
    assert (again["found"], again["open"]) == (0, 1)  # та же находка не повторяется

    # Разобрали: за первую платить не нужно — оффер закрывает следующая.
    w.sql(
        "UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = 'возврат' "
        "WHERE transaction_id = %s",
        first,
    )
    assert w.reconcile()["found"] == 1
    assert set(w.open()) == {second}

    # Начисление закрывает находку само.
    w.pay(user_id, cid, offer, second)
    done = w.reconcile()
    assert (done["found"], done["open"]) == (0, 0)


def test_window_budget_and_daily_limit(world):
    w = world
    cid = w.campaign()

    def _case(at: datetime, campaign_id: str = cid) -> str:
        user_id = w.user()
        w.offer(user_id, campaign_id, at - timedelta(minutes=5))
        return w.purchase(user_id, at)

    _case(NOW - timedelta(minutes=59))  # listener ещё мог не успеть
    settled = _case(NOW - timedelta(minutes=61))
    _case(NOW - timedelta(days=31))  # старше lookback
    oldest = _case(NOW - timedelta(days=29, hours=23))
    day = NOW - timedelta(days=2)
    _case(day, w.campaign(budget=49))  # остатка не хватает на 50 ₽
    enough = _case(day, w.campaign(budget=50))
    capped = w.campaign(daily_limit=80)
    w.pay(w.user(), capped, None, "tx-same-day", amount=40, at=day)  # в тот день 40 из 80
    _case(day, capped)
    # Лимит соседних дней покупку не касается (миграция 016).
    other_days = w.campaign(daily_limit=80)
    for i in (-1, 1):
        at = day + timedelta(days=i)
        w.pay(w.user(), other_days, None, f"tx-other-day{i}", amount=80, at=at)
    own_day = _case(day, other_days)

    w.reconcile()

    assert set(w.open()) == {settled, oldest, enough, own_day}


def test_caps_limit_what_is_owed(world):
    """Сверка сообщает ту сумму, которую заплатило бы начисление (миграция 029)."""
    w = world
    at = NOW - timedelta(days=2)

    def _case(campaign_id: str, already: int = 0) -> str:
        user_id = w.user()
        if already:
            w.pay(user_id, campaign_id, None, f"tx-{user_id}", amount=already, at=at)
        w.offer(user_id, campaign_id, at - timedelta(minutes=5))
        return w.purchase(user_id, at)  # 1000 ₽ по 5 % — 50 ₽

    per_purchase = _case(w.campaign(max_purchase=30))
    monthly = w.campaign(max_month=60)
    first, rest = _case(monthly), _case(monthly, already=45)
    _case(monthly, already=60)  # предел месяца выбран — клиенту ничего не должны

    w.reconcile()

    assert dict(w.sql("SELECT transaction_id, cashback FROM unpaid_purchases")) == {
        per_purchase: 30,
        first: 50,
        rest: 15,
    }


def test_offers_are_checked_in_chunks(world, monkeypatch):
    monkeypatch.setattr(reconcile, "PAIRS_PER_QUERY", 2)
    monkeypatch.setattr(reconcile, "PURCHASES_PER_INSERT", 1)
    w, cid = world, world.campaign()
    day = NOW - timedelta(days=3)
    expected = set()
    for _ in range(5):
        user_id = w.user()
        w.offer(user_id, cid, day)
        expected.add(w.purchase(user_id, day + timedelta(hours=1)))
        w.purchase(user_id, day + timedelta(hours=2))

    summary = w.reconcile()

    assert set(w.open()) == expected
    assert (summary["pairs"], summary["purchases_checked"], summary["found"]) == (5, 10, 5)


def test_nothing_to_check(world):
    assert world.reconcile() == {
        "pairs": 0,
        "purchases_checked": 0,
        "found": 0,
        "cashback": "0",
        "open": 0,
    }
