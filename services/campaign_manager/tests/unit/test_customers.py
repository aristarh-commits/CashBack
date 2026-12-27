"""Карточка клиента: у каждого отказа есть текст, каждый просмотр записан.
Заявление об обезличивании: согласие отзывается вместе с ним, а не позже."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from app.api import customers
from app.schemas import CustomerErasureCreate
from app.security import AuthUser
from fastapi import HTTPException

REPO = Path(__file__).resolve().parents[4]
LISTENER = REPO / "services" / "transaction_listener" / "app"
MIGRATION = REPO / "db_migrations" / "migrations" / "versions" / "030_customer_card.py"
TZ = ZoneInfo("Europe/Moscow")


def test_every_refusal_of_the_listener_has_words():
    engine = (LISTENER / "accrual" / "engine.py").read_text(encoding="utf-8")
    listener = (LISTENER / "listener.py").read_text(encoding="utf-8")
    outcomes = set(re.findall(r'_skip\(\s*"([a-z_]+)"', engine))
    outcomes |= set(re.findall(r'Decision\(\s*"([a-z_]+)"', listener))
    [not_refused] = re.findall(r"_NOT_REFUSED = frozenset\(\{(.+?)\}\)", listener)
    assert "not_eligible" in outcomes and "bad_offer" in outcomes
    assert outcomes - set(re.findall(r'"([a-z_]+)"', not_refused)) == set(customers.REASONS)


def test_every_cause_of_the_database_has_words():
    codes = set(re.findall(r"THEN '([a-z_]+)'", MIGRATION.read_text(encoding="utf-8")))
    codes.add("budget_reserve")  # не отказ в начислении: причину ставит сам сервис
    assert codes == set(customers.CAUSES)


@pytest.mark.parametrize(
    ("purchased", "today", "expected"),
    [
        ("2026-12-05T10:00:00+00:00", date(2026, 12, 20), date(2027, 1, 1)),
        ("2026-12-31T20:59:00+00:00", date(2026, 12, 31), date(2027, 1, 1)),
        # В Москве уже январь.
        ("2026-12-31T21:00:00+00:00", date(2027, 1, 1), date(2027, 2, 1)),
        # Срок наступил, деньги ещё переводят.
        ("2026-12-05T10:00:00+00:00", date(2027, 1, 9), date(2027, 1, 1)),
        ("2026-10-05T10:00:00+00:00", date(2027, 1, 9), date(2027, 1, 1)),
    ],
)
def test_payout_date_of_a_pending_accrual(purchased, today, expected):
    at = datetime.fromisoformat(purchased)
    row = {"status": "PENDING", "purchased_at": at, "accrued_at": at, "paid_at": None}
    assert customers._payout_date(row, TZ, today) == expected


def test_late_accrual_is_promised_by_the_next_payout():
    row = {
        "status": "PENDING",
        "purchased_at": datetime(2026, 12, 5, tzinfo=UTC),
        "accrued_at": datetime(2027, 1, 9, tzinfo=UTC),
        "paid_at": None,
    }
    assert customers._payout_date(row, TZ, date(2027, 1, 9)) == date(2027, 2, 1)


def test_payout_date_of_other_accruals():
    row = {"purchased_at": datetime(2026, 11, 5, tzinfo=UTC), "paid_at": None}
    today = date(2026, 12, 20)
    assert customers._payout_date({**row, "status": "CANCELLED"}, TZ, today) is None
    paid = {**row, "status": "PAID", "paid_at": datetime(2026, 11, 30, 21, 5, tzinfo=UTC)}
    assert customers._payout_date(paid, TZ, today) == date(2026, 12, 1)


# ── обработчики ───────────────────────────────────────────────────────────────
UID = uuid.uuid4()
ADMIN = AuthUser(user_id=str(uuid.uuid4()), email="admin@bank.ru", role="ADMIN")
MOMENT = datetime(2026, 12, 5, 10, tzinfo=UTC)
WAITING = {
    "request_id": uuid.uuid4(),
    "status": "WAITING",
    "customer": "77",
    "reason": "заявление 12",
    "requested_by_email": "admin@bank.ru",
    "requested_at": MOMENT,
    "finished_at": None,
    "waits_for": ["payout"],
}


class Session:
    """Ответы по самому запросу; ``done`` — что выполнено и когда закоммичено."""

    def __init__(self, answers: dict):
        self.answers, self.done = answers, []

    async def execute(self, sql, params=None):
        self.done.append((sql, params))
        return Rows(self.answers.get(sql, []))

    def add(self, entry):
        self.done.append((entry.action, entry))

    async def commit(self):
        self.done.append(("commit", None))

    def ran(self, *sqls) -> list[bool]:
        executed = [sql for sql, _params in self.done]
        return [sql in executed for sql in sqls]


class Rows(list):
    def mappings(self):
        return self

    def first(self):
        return self[0] if self else None

    def one(self):
        [row] = self
        return row

    def scalar_one_or_none(self):
        return self.first()


def _erase(session, number="77"):
    body = CustomerErasureCreate(number=number, reason="заявление 12")
    return customers.request_erasure(UID, body, session=session, admin=ADMIN)


async def test_erasure_revokes_the_consent_in_the_same_transaction():
    session = Session(
        {
            customers._LOCK_CUSTOMER_SQL: [{"external_id": "77", "anonymised_at": None}],
            customers._REQUEST_ERASURE_SQL: [WAITING["request_id"]],
            customers._ERASURE_SQL: [WAITING],
        }
    )
    erasure = await _erase(session, " 77 ")
    assert (erasure.status, erasure.waits_for) == ("WAITING", ["payout"])
    order = [sql for sql, _params in session.done]
    assert order.index(customers._REVOKE_CONSENT_SQL) < order.index("commit") == len(order) - 1
    asked = dict(session.done)[customers._REQUEST_ERASURE_SQL]
    assert (asked["reason"], asked["email"]) == ("заявление 12", "admin@bank.ru")
    # Журнал не обезличить, поэтому ни номера, ни причины в нём нет.
    entry = dict(session.done)["customer.erasure_requested"]
    assert (entry.target, entry.target_id, entry.note) == (None, str(UID), None)


@pytest.mark.parametrize(
    ("customer", "number", "created", "code"),
    [
        ([], "77", [], 404),
        ([{"external_id": "anon-1", "anonymised_at": MOMENT}], "anon-1", [], 409),
        ([{"external_id": "77", "anonymised_at": None}], "78", [], 422),
        ([{"external_id": "77", "anonymised_at": None}], "77", [], 409),  # запрос уже есть
    ],
)
async def test_refused_erasure_changes_nothing(customer, number, created, code):
    session = Session(
        {customers._LOCK_CUSTOMER_SQL: customer, customers._REQUEST_ERASURE_SQL: created}
    )
    with pytest.raises(HTTPException) as exc:
        await _erase(session, number)
    assert exc.value.status_code == code
    assert session.ran(customers._REVOKE_CONSENT_SQL, "commit") == [False, False]


async def test_waiting_erasure_can_be_cancelled_once():
    session = Session({customers._CANCEL_ERASURE_SQL: [WAITING["request_id"]]})
    response = await customers.cancel_erasure(UID, session=session, admin=ADMIN)
    assert response.status_code == 204
    assert [step for step, _ in session.done][-2:] == ["customer.erasure_cancelled", "commit"]
    session = Session({})
    with pytest.raises(HTTPException) as exc:
        await customers.cancel_erasure(UID, session=session, admin=ADMIN)
    assert exc.value.status_code == 404 and session.ran("commit") == [False]


async def test_erasure_journal_lists_requests():
    session = Session({customers._ERASURES_SQL: [WAITING]})
    [row] = await customers.list_erasures(session=session, _admin=ADMIN)
    assert (row.customer, row.requested_by_email) == ("77", "admin@bank.ru")


async def test_card_translates_codes_and_searches_by_both_numbers():
    found = {
        "user_id": UID,
        "external_id": "77",
        "segment_id": 5,
        "rfm_score": 4,
        "created_at": MOMENT,
        "consent": "REVOKED",
        "consent_at": MOMENT,
        "anonymised_at": None,
    }
    refusal = {
        "transaction_id": "tx-1",
        "campaign_name": None,
        "mcc_code": "5411",
        "amount": Decimal("100"),
        "purchased_at": MOMENT,
        "code": "not_eligible",
        "causes": ["consent", "brand_new_code"],
    }
    session = Session(
        {
            customers._CUSTOMER_SQL: [found],
            customers._MONEY_SQL: [{"pending": 0, "paid": 0, "refund_debt": 0}],
            customers._ERASURE_SQL: [WAITING],
            customers._EXCLUDED_SQL: [{"mcc_code": "5812"}],
            customers._REFUSALS_SQL: [refusal],
        }
    )
    card = await customers.customer_card(f" {UID} ", session=session, viewer=ADMIN)
    assert dict(session.done)[customers._CUSTOMER_SQL] == {"number": str(UID), "user_id": str(UID)}
    viewed = dict(session.done)["customer.viewed"]
    assert (viewed.actor_email, viewed.target, viewed.target_id) == (ADMIN.email, None, str(UID))
    assert session.done[-1] == ("commit", None)
    assert (card.external_id, card.excluded_mcc) == ("77", ["5812"])
    assert card.erasure is not None and card.erasure.status == "WAITING"
    [shown] = card.refusals
    assert shown.reason == customers.REASONS["not_eligible"]
    # Код, для которого слов ещё нет, виден как есть, а не теряется.
    assert shown.causes == [customers.CAUSES["consent"], "brand_new_code"]


async def test_unknown_customer_is_404():
    session = Session({})
    with pytest.raises(HTTPException) as exc:
        await customers.customer_card("нет такого", session=session, viewer=ADMIN)
    assert exc.value.status_code == 404
    assert dict(session.done)[customers._CUSTOMER_SQL]["user_id"] is None
    assert session.ran("commit") == [False]
