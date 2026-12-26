"""Запуск кампании вдвоём на настоящем Postgres: отправка, подтверждение
другим сотрудником, возврат с причиной (миграция 032)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from tests.integration.test_campaigns_crud import _payload

pytestmark = pytest.mark.integration


async def _draft(stack, headers=None, **over) -> str:
    r = await stack.client.post("/campaigns", headers=headers, json=_payload(**over))
    assert r.status_code == 201, r.text
    return r.json()["campaign_id"]


async def _submit(stack, cid, headers=None) -> str:
    r = await stack.client.post(f"/campaigns/{cid}/submit", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["launch"]["submitted_at"]


async def _approve(stack, cid, seen, headers=None):
    return await stack.client.post(
        f"/campaigns/{cid}/approve", headers=headers, json={"submitted_at": seen}
    )


async def _campaign(stack, cid) -> dict:
    return (await stack.client.get(f"/campaigns/{cid}")).json()


async def test_second_employee_launches_what_was_submitted(stack, employee):
    second = await employee()
    admin = (await stack.client.get("/auth/me")).json()["full_name"]
    cid = await _draft(stack)
    assert (await _campaign(stack, cid))["launch"]["author"] == admin
    seen = await _submit(stack, cid)
    assert (await _campaign(stack, cid))["status"] == "DRAFT"

    r = await _approve(stack, cid, seen, second)
    assert r.status_code == 200, r.text
    assert (r.json()["previous"], r.json()["current"]) == ("DRAFT", "ACTIVE")
    row = await _campaign(stack, cid)
    assert row["status"] == "ACTIVE"
    launch = row["launch"]
    assert (launch["submitted_by_name"], launch["approved_by_name"]) == (
        admin,
        "MARKETER second@bank.ru",
    )
    assert launch["approved_at"] is not None
    listed = (await stack.client.get("/campaigns")).json()
    assert [c["launch"] for c in listed if c["campaign_id"] == cid] == [launch]
    # Дальше хватает одного: условия запущенной кампании не меняются.
    for action in ("pause", "activate"):
        r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": action})
        assert r.status_code == 200, r.text


async def test_nobody_launches_their_own_campaign(stack, employee):
    second = await employee()
    third = await employee("third@bank.ru")
    # Автор — маркетолог, отправил администратор: подтвердить не может никто из них.
    cid = await _draft(stack, second)
    seen = await _submit(stack, cid)
    for headers in (None, second):
        r = await _approve(stack, cid, seen, headers)
        assert r.status_code == 403 and "another employee" in r.json()["detail"]
    r = await stack.client.patch(f"/campaigns/{cid}/status", params={"action": "activate"})
    assert r.status_code == 409 and "another employee" in r.json()["detail"]
    assert (await _campaign(stack, cid))["status"] == "DRAFT"
    assert (await _approve(stack, cid, seen, third)).status_code == 200


async def test_approval_needs_its_own_permission(stack, employee):
    analyst = await employee("analyst@bank.ru", "ANALYST")
    cid = await _draft(stack)
    seen = await _submit(stack, cid)
    r = await _approve(stack, cid, seen, analyst)
    assert r.json()["detail"] == "role ANALYST lacks permission 'campaigns_approve'"


async def test_edit_withdraws_the_submission(stack, employee):
    second = await employee()
    cid = await _draft(stack)
    seen = await _submit(stack, cid)
    r = await stack.client.patch(f"/campaigns/{cid}", json={"cashback_rate": "9"})
    assert r.status_code == 200 and r.json()["launch"]["submitted_at"] is None
    r = await _approve(stack, cid, seen, second)
    assert (r.status_code, r.json()["detail"]) == (409, "campaign is not submitted for launch")
    # Отправили заново — подтвердить можно только новую отправку.
    again = await _submit(stack, cid)
    r = await _approve(stack, cid, seen, second)
    assert r.status_code == 409 and "changed after you opened it" in r.json()["detail"]
    assert (await _approve(stack, cid, again, second)).status_code == 200


async def test_returned_campaign_carries_the_reason(stack, employee):
    second = await employee()
    cid = await _draft(stack)
    seen = await _submit(stack, cid)
    url = f"/campaigns/{cid}/return"
    r = await stack.client.post(url, headers=second, json={"submitted_at": seen, "reason": "  "})
    assert r.status_code == 422
    r = await stack.client.post(
        url, headers=second, json={"submitted_at": seen, "reason": " Бюджет не согласован "}
    )
    assert r.status_code == 200, r.text
    launch = r.json()["launch"]
    assert (launch["return_reason"], launch["submitted_at"]) == ("Бюджет не согласован", None)
    assert (await _approve(stack, cid, seen, second)).status_code == 409
    await _submit(stack, cid)
    assert (await _campaign(stack, cid))["launch"]["return_reason"] is None


async def test_submit_only_a_draft_that_can_still_run(stack, employee, launch):
    cid = await _draft(stack)
    await _submit(stack, cid)
    r = await stack.client.post(f"/campaigns/{cid}/submit")
    assert (r.status_code, r.json()["detail"]) == (409, "campaign is already submitted for launch")

    over = datetime.now(UTC) - timedelta(days=1)
    ended = await _draft(
        stack, start_date=(over - timedelta(days=5)).isoformat(), end_date=over.isoformat()
    )
    r = await stack.client.post(f"/campaigns/{ended}/submit")
    assert r.status_code == 409 and "already ended" in r.json()["detail"]

    running = await _draft(stack)
    await launch(running)
    r = await stack.client.post(f"/campaigns/{running}/submit")
    assert r.status_code == 409 and "only DRAFT" in r.json()["detail"]


async def test_two_approvals_launch_once(stack, employee):
    second, third = await employee(), await employee("third@bank.ru")
    cid = await _draft(stack)
    seen = await _submit(stack, cid)
    results = await asyncio.gather(
        _approve(stack, cid, seen, second), _approve(stack, cid, seen, third)
    )
    assert sorted(r.status_code for r in results) == [200, 409]


async def test_database_itself_refuses_one_person(stack):
    cid = await _draft(stack)
    async with stack.engine.connect() as conn:
        with pytest.raises(Exception, match="ck_campaign_two_people"):
            await conn.execute(
                text(
                    "UPDATE cashback_campaigns SET approved_by = created_by WHERE campaign_id = :c"
                ),
                {"c": cid},
            )
