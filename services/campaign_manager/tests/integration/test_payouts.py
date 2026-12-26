"""Реестры выплат: что входит, что уходит в банк и что из этого «выплачено»."""

from __future__ import annotations

import asyncio
import csv
import io
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from app import scheduling
from app.payout_calendar import month_start, next_month

from tests.integration.test_money_integrity import _accrual, _campaign, _now, _sql, _user

pytestmark = pytest.mark.integration

MOSCOW = ZoneInfo("Europe/Moscow")


def _month() -> datetime:
    return month_start(_now(), MOSCOW)


def _past(days: int = 1) -> datetime:
    """Покупка прошлых месяцев."""
    return _month() - timedelta(days=days)


async def _overview(stack) -> dict:
    r = await stack.client.get("/payouts")
    assert r.status_code == 200, r.text
    return r.json()


async def _due(stack) -> tuple:
    due = (await _overview(stack))["due"]
    return due["customers"], due["purchases"], due["amount"], due["held"]


async def _form(stack) -> dict:
    r = await stack.client.post("/payouts/registers")
    assert r.status_code == 201, r.text
    return r.json()


async def _file(stack, register: dict) -> dict[str, str]:
    r = await stack.client.get(f"/payouts/registers/{register['register_id']}/file")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert f"payout-{register['register_id']}.csv" in r.headers["content-disposition"]
    header, *rows = csv.reader(io.StringIO(r.text))
    assert header == ["customer", "amount", "currency"]
    assert {currency for _, _, currency in rows} <= {"RUB"}
    return {customer: amount for customer, amount, _ in rows}


async def _confirm(stack, register: dict, *refused: str):
    return await stack.client.post(
        f"/payouts/registers/{register['register_id']}/confirm", json={"refused": list(refused)}
    )


async def _pay(stack) -> dict:
    r = await _confirm(stack, await _form(stack))
    assert r.status_code == 200, r.text
    return r.json()


async def _ledger(e, uid) -> list[tuple]:
    rows = await _sql(
        e,
        "SELECT cashback_amount, status::text, paid_amount, paid_at IS NOT NULL"
        "  FROM cashback_accruals WHERE user_id = :uid ORDER BY cashback_amount",
        uid=uid,
    )
    return [
        (str(amount), status, None if paid is None else str(paid), dated)
        for amount, status, paid, dated in rows
    ]


async def _number(e, uid) -> str:
    return (await _sql(e, "SELECT external_id FROM users WHERE user_id = :uid", uid=uid))[0][0]


async def _returned(e, uid, was: str, left: str = "0.00") -> None:
    """Покупку вернули: то же, что делает transaction_listener."""
    await _sql(
        e,
        "UPDATE cashback_accruals SET refunded_amount = 500, cashback_amount = :left,"
        " paid_amount = CASE WHEN status = 'PAID' THEN COALESCE(paid_amount, cashback_amount) END"
        " WHERE user_id = :uid AND cashback_amount = :was",
        uid=uid,
        was=Decimal(was),
        left=Decimal(left),
    )


async def test_register_takes_what_was_bought_before_this_month(stack):
    """Считается месяц покупки по Москве, а не начисления. Кампания уже не
    работает, согласие отозвано — начисленное всё равно должны. «Выплачено» —
    только после подтверждения."""
    e = stack.engine
    uid, cid = await _user(e, consents=("GRANTED", "REVOKED")), await _campaign(e, status="PAUSED")
    other = await _user(e)
    await _accrual(e, uid, cid, "1.00", at=_past(40), bought=_past(40))
    await _accrual(e, uid, cid, "2.00", at=_month(), bought=_month() - timedelta(seconds=1))
    await _accrual(e, uid, cid, "4.00", at=_month(), bought=_month())
    await _accrual(e, other, cid, "8.00", at=_past())  # до 015: время покупки неизвестно

    assert await _due(stack) == (2, 3, "11.00", "0.00")
    register = await _form(stack)

    today = _now().astimezone(MOSCOW).date()
    assert (register["status"], register["payout_date"]) == ("OPEN", str(today.replace(day=1)))
    assert (register["customers"], register["purchases"], register["amount"]) == (2, 3, "11.00")
    assert register["created_by_name"] and register["closed_at"] is None
    assert await _file(stack, register) == {
        await _number(e, uid): "3.00",
        await _number(e, other): "8.00",
    }
    assert {row[1] for row in await _ledger(e, uid)} == {"PENDING"}
    seen = await _overview(stack)
    assert seen["due"] is None and seen["registers"] == [register]
    assert seen["next"] == {"payout_date": str(next_month(today)), "amount": "4.00"}

    closed = (await _confirm(stack, register)).json()
    assert (closed["status"], closed["refused_customers"]) == ("CONFIRMED", 0)
    assert closed["closed_by_name"] and closed["closed_at"]
    assert await _ledger(e, uid) == [
        ("1.00", "PAID", None, True),
        ("2.00", "PAID", None, True),
        ("4.00", "PENDING", None, False),
    ]
    assert await _due(stack) == (0, 0, "0.00", "0.00")
    r = await stack.client.post("/payouts/registers")
    assert (r.status_code, r.json()["detail"]) == (409, "nothing to pay yet")
    assert (await _overview(stack))["registers"] == [closed]  # пустой реестр не остался
    assert await _file(stack, closed)  # файл подтверждённого реестра можно взять снова


async def test_debt_for_returned_purchases_is_held_back(stack):
    """Долг 12.00 гасится выплатами самого клиента, остаток ждёт следующих;
    чужие выплаты он не трогает, нулевой кэшбэк не выплачивается."""
    e = stack.engine
    cid = await _campaign(e)
    uid, other = await _user(e), await _user(e)
    await _accrual(e, uid, cid, "20.00", at=_past(90))
    await _pay(stack)
    await _returned(e, uid, "20.00", left="8.00")
    await _accrual(e, uid, cid, "5.00", at=_past(60))
    await _accrual(e, uid, cid, "0.00", at=_past(61))  # возвращена до выплаты
    await _accrual(e, other, cid, "3.00", at=_past(60))

    assert await _due(stack) == (1, 2, "3.00", "5.00")
    register = await _form(stack)
    assert await _file(stack, register) == {await _number(e, other): "3.00"}
    assert (register["customers"], register["amount"], register["held"]) == (1, "3.00", "5.00")
    await _confirm(stack, register)
    assert await _ledger(e, uid) == [
        ("0.00", "PENDING", None, False),
        ("5.00", "PAID", "0.00", True),
        ("8.00", "PAID", "20.00", True),
    ]
    assert await _ledger(e, other) == [("3.00", "PAID", None, True)]

    # Осталось удержать 7.00 из двух начислений: 10.00 + 4.00 - 7.00.
    await _accrual(e, uid, cid, "10.00", at=_past(50))
    await _accrual(e, uid, cid, "4.00", at=_past(45))
    paid = await _pay(stack)
    assert (paid["customers"], paid["amount"], paid["held"]) == (1, "7.00", "7.00")
    [(received, due)] = await _sql(
        e,
        "SELECT sum(COALESCE(paid_amount, cashback_amount)), sum(cashback_amount) "
        "FROM cashback_accruals WHERE user_id = :uid AND status = 'PAID'",
        uid=uid,
    )
    assert received == due == Decimal("27.00")  # получил ровно положенное


async def test_purchase_returned_after_the_file_was_sent_becomes_a_debt(stack):
    """Банк перевёл то, что в файле: разницу удержит следующий реестр."""
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _accrual(e, uid, cid, "30.00", at=_past(40))
    await _accrual(e, uid, cid, "20.00", at=_past(41))
    register = await _form(stack)
    await _returned(e, uid, "30.00", left="10.00")
    await _returned(e, uid, "20.00")

    assert await _file(stack, register) == {await _number(e, uid): "50.00"}
    await _confirm(stack, register)
    assert await _ledger(e, uid) == [
        ("0.00", "PAID", "20.00", True),
        ("10.00", "PAID", "30.00", True),
    ]
    await _accrual(e, uid, cid, "100.00", at=_past(20))
    assert await _due(stack) == (1, 1, "60.00", "40.00")


async def test_refused_customers_go_to_the_next_register(stack):
    e = stack.engine
    cid = await _campaign(e)
    uid, other = await _user(e), await _user(e)
    await _accrual(e, uid, cid, "5.00", at=_past(40))
    await _accrual(e, uid, cid, "6.00", at=_past(41))
    await _accrual(e, other, cid, "3.00", at=_past(40))
    number = await _number(e, uid)
    register = await _form(stack)

    # Опечатка в номере не должна пройти молча: ничего не изменилось.
    r = await _confirm(stack, register, number, "нет такого")
    assert r.status_code == 422
    assert r.json()["detail"] == {
        "message": "not in the file",
        "customers": ["нет такого"],
        "total": 1,
    }
    assert (await _overview(stack))["registers"] == [register]

    closed = (await _confirm(stack, register, f" {number} ", number)).json()
    assert (closed["refused_customers"], closed["refused_amount"]) == (1, "11.00")
    assert {row[1] for row in await _ledger(e, uid)} == {"PENDING"}
    assert await _ledger(e, other) == [("3.00", "PAID", None, True)]
    card = (await stack.client.get("/customers/card", params={"number": number})).json()
    assert {(a["payout_register"], a["payout_refused"]) for a in card["accruals"]} == {
        (register["register_id"], True)
    }

    again = await _pay(stack)
    assert (again["customers"], again["amount"]) == (1, "11.00")
    assert {row[1] for row in await _ledger(e, uid)} == {"PAID"}
    card = (await stack.client.get("/customers/card", params={"number": number})).json()
    assert {(a["payout_register"], a["payout_refused"]) for a in card["accruals"]} == {
        (again["register_id"], False)
    }


async def test_cancelled_register_pays_nobody(stack):
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _accrual(e, uid, cid, "5.00", at=_past(40))
    register = await _form(stack)
    path = f"/payouts/registers/{register['register_id']}"
    r = await stack.client.post(f"{path}/cancel")
    assert (r.status_code, r.json()["status"]) == (200, "CANCELLED")

    assert await _ledger(e, uid) == [("5.00", "PENDING", None, False)]
    assert (await stack.client.get(f"{path}/file")).status_code == 409
    assert (await _confirm(stack, register)).status_code == 409
    assert (await stack.client.post(f"{path}/cancel")).status_code == 409
    card = (
        await stack.client.get("/customers/card", params={"number": await _number(e, uid)})
    ).json()
    assert card["accruals"][0]["payout_register"] is None
    assert (await _pay(stack))["amount"] == "5.00"
    for call in ("confirm", "cancel"):
        r = await stack.client.post(f"/payouts/registers/999999/{call}", json={})
        assert r.status_code == 404


async def test_two_employees_at_once(stack):
    """Второй реестр удержал бы тот же долг снова, второе закрытие — отменило бы
    подтверждённое."""
    e = stack.engine
    uid, cid = await _user(e), await _campaign(e)
    await _accrual(e, uid, cid, "5.00", at=_past(40))
    forming = await asyncio.gather(*(stack.client.post("/payouts/registers") for _ in range(4)))
    assert sorted(r.status_code for r in forming) == [201, 409, 409, 409]
    [register] = [r.json() for r in forming if r.status_code == 201]
    path = f"/payouts/registers/{register['register_id']}"
    closing = await asyncio.gather(
        *(stack.client.post(f"{path}/{how}", json={}) for how in ("confirm", "cancel") * 2)
    )
    assert sorted(r.status_code for r in closing) == [200, 409, 409, 409]


async def test_payouts_need_their_own_permission(stack, employee):
    headers = await employee()  # маркетолог
    for method, path in (("GET", ""), ("POST", "/registers"), ("GET", "/registers/1/file")):
        r = await stack.client.request(method, f"/payouts{path}", headers=headers)
        assert r.status_code == 403, path


async def test_overdue_payout_is_seen_by_the_alert(stack):
    e, moscow = stack.engine, {"tz": MOSCOW}
    cid = await _campaign(e)
    uid, late = await _user(e), await _user(e)

    async def waiting() -> float:
        await scheduling.export_payouts(e, **moscow)
        return scheduling.PAYOUT_WAITING_SINCE._value.get()

    assert math.isnan(await waiting())
    # Опоздавшая покупка: 1-е число прошло без неё, её ждут к следующему.
    await _accrual(e, late, cid, "1.00", at=_now(), bought=_past())
    assert math.isnan(await waiting())
    register = await _form(stack)
    created = datetime.fromisoformat(register["created_at"]).timestamp()
    assert await waiting() == pytest.approx(created)  # реестр ждёт подтверждения
    await _confirm(stack, register)
    assert math.isnan(await waiting())

    await _accrual(e, uid, cid, "5.00", at=_past(40))
    assert await waiting() == _month().timestamp()
    register = await _form(stack)
    assert await waiting() == _month().timestamp()
    await _confirm(stack, register, await _number(e, uid))
    assert math.isnan(await waiting())  # банк отказал — решали, ждёт следующего месяца
    later = _now().astimezone(UTC) + timedelta(days=32)
    await scheduling.export_payouts(e, now=later, **moscow)
    assert scheduling.PAYOUT_WAITING_SINCE._value.get() == month_start(later, MOSCOW).timestamp()
