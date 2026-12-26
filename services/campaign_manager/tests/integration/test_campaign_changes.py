"""Пополнение бюджета и продление срока запущенной кампании (миграция 034)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.integration.test_campaigns_crud import _payload, _sql

pytestmark = pytest.mark.integration

LATER = (datetime.now(UTC) + timedelta(days=60)).replace(microsecond=0)


@pytest.fixture
async def running(stack, launch) -> str:
    """Запущенная кампания администратора: бюджет 10 000 ₽, конец через 30 дней."""
    r = await stack.client.post("/campaigns", json=_payload())
    await launch(r.json()["campaign_id"])
    return r.json()["campaign_id"]


async def _campaign(stack, cid) -> dict:
    return (await stack.client.get(f"/campaigns/{cid}")).json()


async def _ask(stack, cid, headers=None, **new):
    return await stack.client.post(f"/campaigns/{cid}/changes", headers=headers, json=new)


async def _asked(stack, cid, **new) -> str:
    r = await _ask(stack, cid, **new)
    assert r.status_code == 201, r.text
    return r.json()["changes"][0]["change_id"]


async def _approve(stack, cid, change, headers=None):
    return await stack.client.post(f"/campaigns/{cid}/changes/{change}/approve", headers=headers)


async def test_second_employee_adds_money_and_days(stack, employee, running):
    second = await employee()
    before = await _campaign(stack, running)
    assert before["changes"] == []
    change = await _asked(stack, running, budget_total="25000", end_date=LATER.isoformat())
    # Пока решения нет, кампания работает как работала.
    waiting = await _campaign(stack, running)
    assert {k: v for k, v in waiting.items() if k != "changes"} == {
        k: v for k, v in before.items() if k != "changes"
    }
    [asked] = waiting["changes"]
    assert (asked["status"], asked["budget_from"], asked["budget_to"]) == (
        "PENDING",
        "10000.00",
        "25000.00",
    )
    assert asked["requested_by_name"] and asked["decided_by_name"] is None

    r = await _approve(stack, running, change, second)
    assert r.status_code == 200, r.text
    row = r.json()
    assert (row["status"], row["budget_total"]) == ("ACTIVE", "25000.00")
    assert datetime.fromisoformat(row["end_date"]) == LATER
    [done] = row["changes"]
    assert (done["status"], done["decided_by_name"]) == ("APPROVED", "MARKETER second@bank.ru")
    listed = (await stack.client.get("/campaigns")).json()
    assert [c["changes"] for c in listed if c["campaign_id"] == running] == [[done]]
    # Ставка, категории и всё остальное — прежние.
    changed = {k for k in row if row[k] != before[k]}
    assert changed == {"budget_total", "end_date", "changes"}


async def test_money_alone_leaves_the_end_date(stack, employee, running):
    before = await _campaign(stack, running)
    change = await _asked(stack, running, budget_total="10000.01")
    r = await _approve(stack, running, change, await employee())
    assert (r.json()["budget_total"], r.json()["end_date"]) == ("10000.01", before["end_date"])


async def test_topped_up_campaign_offers_and_pays_again(stack, employee, running):
    """Бюджет кончился — кампании нет ни для предложений, ни для начислений."""
    await _sql(
        stack.engine,
        "UPDATE cashback_campaigns SET budget_spent = budget_total WHERE campaign_id = :c",
        c=running,
    )
    assert (await _campaign(stack, running))["offers_stopped"] is True
    change = await _asked(stack, running, budget_total="20000")
    r = await _approve(stack, running, change, await employee())
    assert r.json()["offers_stopped"] is False
    budget = (await stack.client.get(f"/campaigns/{running}/budget")).json()
    assert Decimal(str(budget["remaining"])) == 10000


async def test_nobody_approves_their_own_change(stack, employee, running):
    marketer = await employee()
    r = await _ask(stack, running, marketer, budget_total="20000")
    change = r.json()["changes"][0]["change_id"]
    r = await _approve(stack, running, change, marketer)
    assert r.status_code == 403 and "another employee" in r.json()["detail"]
    assert (await _campaign(stack, running))["budget_total"] == "10000.00"
    # Автор кампании — администратор: чужой запрос подтвердить может и он.
    assert (await _approve(stack, running, change)).status_code == 200


async def test_permissions(stack, employee, running):
    analyst = await employee("analyst@bank.ru", "ANALYST")
    r = await _ask(stack, running, analyst, budget_total="20000")
    assert r.json()["detail"] == "role ANALYST lacks permission 'campaigns_edit'"
    change = await _asked(stack, running, budget_total="20000")
    r = await _approve(stack, running, change, analyst)
    assert r.json()["detail"] == "role ANALYST lacks permission 'campaigns_approve'"


async def test_only_more_money_and_only_later(stack, running):
    for new, code in (
        ({"budget_total": "10000"}, 422),
        ({"budget_total": "9999.99"}, 422),
        ({"end_date": (datetime.now(UTC) + timedelta(days=5)).isoformat()}, 422),
        ({"budget_total": "20000", "end_date": datetime.now(UTC).isoformat()}, 422),
        ({}, 422),
        ({"budget_total": None}, 422),
        ({"budget_total": "20000", "cashback_rate": "10"}, 422),
        ({"budget_total": "20000", "mcc_codes": ["5411"]}, 422),
        ({"budget_total": "1e20"}, 422),
    ):
        r = await _ask(stack, running, **new)
        assert r.status_code == code, (new, r.text)
    assert (await _campaign(stack, running))["changes"] == []


async def test_reject_with_a_reason_then_ask_again(stack, employee, running):
    second = await employee()
    change = await _asked(stack, running, budget_total="20000")
    url = f"/campaigns/{running}/changes/{change}/reject"
    for bad in ("  ", "a\x00b"):
        r = await stack.client.post(url, headers=second, json={"reason": bad})
        assert r.status_code == 422
    r = await stack.client.post(url, headers=second, json={"reason": " Нет денег до июля "})
    assert r.status_code == 200, r.text
    row = r.json()
    assert (row["budget_total"], row["changes"][0]["reason"]) == ("10000.00", "Нет денег до июля")
    r = await _approve(stack, running, change, second)
    assert r.status_code == 409 and "already decided" in r.json()["detail"]
    again = await _asked(stack, running, budget_total="15000")
    assert [c["status"] for c in (await _campaign(stack, running))["changes"]] == [
        "PENDING",
        "REJECTED",
    ]
    assert (await _approve(stack, running, again, second)).status_code == 200


async def test_one_change_waits_at_a_time_and_can_be_withdrawn(stack, running):
    change = await _asked(stack, running, budget_total="20000")
    r = await _ask(stack, running, budget_total="30000")
    assert (r.status_code, r.json()["detail"]) == (409, "a change is already waiting for approval")
    r = await stack.client.delete(f"/campaigns/{running}/changes/{change}")
    assert r.status_code == 200 and r.json()["changes"][0]["status"] == "WITHDRAWN"
    assert (await stack.client.delete(f"/campaigns/{running}/changes/{change}")).status_code == 409
    await _asked(stack, running, budget_total="30000")


async def test_only_a_running_campaign(stack, employee, running, launch):
    second = await employee()
    draft = (await stack.client.post("/campaigns", json=_payload())).json()["campaign_id"]
    r = await _ask(stack, draft, budget_total="20000")
    assert r.status_code == 409 and "only a running campaign" in r.json()["detail"]
    assert (await _ask(stack, uuid.uuid4(), budget_total="20000")).status_code == 404

    # На паузе — можно; завершили, пока запрос ждал, — уже нельзя.
    status = f"/campaigns/{running}/status"
    await stack.client.patch(status, params={"action": "pause"})
    change = await _asked(stack, running, budget_total="20000")
    assert (await _approve(stack, draft, change, second)).status_code == 404  # чужая кампания
    await stack.client.patch(status, params={"action": "activate"})
    await stack.client.patch(status, params={"action": "complete"})
    r = await _approve(stack, running, change, second)
    assert r.status_code == 409 and "status=COMPLETED" in r.json()["detail"]
    row = await _campaign(stack, running)
    assert (row["budget_total"], row["changes"][0]["status"]) == ("10000.00", "PENDING")


async def test_ended_campaign_does_not_come_back(stack, employee, running):
    """Планировщик завершает кампанию не в ту же секунду: срок уже вышел — поздно."""
    change = await _asked(stack, running, end_date=LATER.isoformat())
    await _sql(
        stack.engine,
        "UPDATE cashback_campaigns SET end_date = now() - interval '1 minute'"
        " WHERE campaign_id = :c",
        c=running,
    )
    r = await _approve(stack, running, change, await employee())
    assert r.status_code == 409 and "already ended" in r.json()["detail"]


async def test_two_decisions_at_once_leave_one(stack, employee, running):
    second, third = await employee(), await employee("third@bank.ru")
    change = await _asked(stack, running, budget_total="20000")
    answers = await asyncio.gather(
        _approve(stack, running, change, second),
        stack.client.post(
            f"/campaigns/{running}/changes/{change}/reject",
            headers=third,
            json={"reason": "Рано"},
        ),
        _approve(stack, running, change, third),
    )
    assert sorted(r.status_code for r in answers) == [200, 409, 409]
    row = await _campaign(stack, running)
    approved = row["changes"][0]["status"] == "APPROVED"
    assert row["budget_total"] == ("20000.00" if approved else "10000.00")
