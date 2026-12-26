"""Журнал действий сотрудников на настоящем Postgres (миграция 036)."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app import login_code
from app.config import get_settings
from app.journal import ACTIONS, FIELDS

from tests.integration.conftest import BOOTSTRAP_PASSWORD, EMPLOYEE_PASSWORD
from tests.integration.test_ab_testing import _payload as _experiment
from tests.integration.test_campaigns_crud import _payload
from tests.integration.test_money_integrity import _accrual, _campaign, _sql, _user
from tests.integration.test_operations import _finding
from tests.integration.test_payouts import _past

pytestmark = pytest.mark.integration

ADMIN = "admin@bank.ru"
SECOND = "second@bank.ru"


async def _journal(stack, headers=None, **params) -> dict:
    r = await stack.client.get("/journal", params=params, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _entries(stack, **params) -> list[tuple]:
    """(кто, код, над чем) — в том порядке, в каком это делали."""
    actions = (await _journal(stack, **params))["actions"]
    return [(a["email"], a["action"], a["target"]) for a in reversed(actions)]


async def _changes(stack, action: str) -> dict[str, tuple]:
    """Что изменило последнее такое действие: подпись поля → (было, стало)."""
    entry = next(a for a in (await _journal(stack))["actions"] if a["action"] == action)
    return {c["label"]: (c["was"], c["now"]) for c in entry["changes"]}


async def _id(stack, email: str) -> str:
    users = (await stack.client.get("/auth/users")).json()
    return next(u["user_id"] for u in users if u["email"] == email)


async def test_accounts_and_rights(stack, employee):
    """Вопросы, с которых журнал начался: кто завёл учётку и кто поменял права."""
    second = await employee(SECOND)
    uid = await _id(stack, SECOND)
    await stack.client.patch(f"/auth/users/{uid}", json={"full_name": "Мария Соколова"})
    await stack.client.patch(
        "/roles/MARKETER/permissions", json={"permissions": {"users": True, "dashboard": True}}
    )
    # То же самое ещё раз ничего не меняет — и не записывается.
    await stack.client.patch("/roles/MARKETER/permissions", json={"permissions": {"users": True}})
    await stack.client.patch(f"/auth/users/{uid}", json={"full_name": "Мария Соколова"})
    r = await stack.client.post(
        "/auth/users",
        headers=second,
        json={
            "email": "Analyst@bank.ru",
            "password": "Temporary-pass-42",
            "full_name": "Иван Петров",
            "role": "ANALYST",
        },
    )
    assert r.status_code == 201, r.text
    await stack.client.patch(
        f"/auth/users/{uid}", json={"role": "ANALYST", "password": "Another-temporary-42"}
    )

    assert await _entries(stack, group="staff") == [
        (ADMIN, "user.created", SECOND),
        (SECOND, "user.password_changed", None),
        (ADMIN, "user.updated", SECOND),
        (ADMIN, "role.updated", "MARKETER"),
        (SECOND, "user.created", "analyst@bank.ru"),
        (ADMIN, "user.password_reset", SECOND),
        (ADMIN, "user.updated", SECOND),
    ]
    assert await _changes(stack, "role.updated") == {"Пользователи — управление": (False, True)}
    assert await _changes(stack, "user.updated") == {"Роль": ("MARKETER", "ANALYST")}
    created = next(
        a for a in (await _journal(stack))["actions"] if a["target"] == "analyst@bank.ru"
    )
    # Имя — нынешнее, а паролей в журнале нет.
    assert (created["name"], created["title"]) == ("Мария Соколова", "Учётка создана")
    stored = str(await _sql(stack.engine, "SELECT to_jsonb(a) FROM staff_actions a"))
    assert "pass" in stored and "Temporary" not in stored and "temporary" not in stored


async def test_deleted_campaign_is_still_named(stack):
    r = await stack.client.post("/campaigns", json=_payload(name="Лишняя", budget_total="7000.00"))
    cid = r.json()["campaign_id"]
    r = await stack.client.patch(
        f"/campaigns/{cid}",
        json={"mcc_codes": ["5812"], "daily_limit": "500", "cashback_rate": "3"},
    )
    assert r.status_code == 200, r.text
    assert await _changes(stack, "campaign.edited") == {
        "Категории": (["5411", "5812"], ["5812"]),
        "Дневной лимит": (None, "500"),
    }
    assert (await stack.client.delete(f"/campaigns/{cid}")).status_code == 204

    assert await _entries(stack, group="campaigns", search="лишняя") == [
        (ADMIN, "campaign.created", "Лишняя"),
        (ADMIN, "campaign.edited", "Лишняя"),
        (ADMIN, "campaign.deleted", "Лишняя"),
    ]
    gone = await _changes(stack, "campaign.deleted")
    assert (gone["Бюджет"], gone["Ставка"]) == (("7000.00", None), ("3.00", None))


async def test_refused_action_leaves_no_trace(stack, employee):
    second = await employee(SECOND)
    r = await stack.client.post("/campaigns", json=_payload())
    cid = r.json()["campaign_id"]
    seen = (await stack.client.post(f"/campaigns/{cid}/submit")).json()["launch"]["submitted_at"]
    before = await _entries(stack)
    refused = [
        await stack.client.post(f"/campaigns/{cid}/approve", json={"submitted_at": seen}),
        await stack.client.delete(f"/campaigns/{cid}", headers=second),
        await stack.client.patch(f"/campaigns/{cid}/status", params={"action": "pause"}),
        await stack.client.post("/payouts/registers"),
        await stack.client.get("/customers/card", params={"number": "нет такого"}),
    ]
    assert [r.status_code for r in refused] == [403, 403, 409, 409, 404]
    r = await stack.client.post("/auth/login", json={"email": ADMIN, "password": "не тот пароль"})
    assert r.status_code == 401
    assert await _entries(stack) == before


async def test_customer_is_named_until_anonymised(stack):
    """Кто смотрел карточку, видно и по номеру клиента, а после обезличивания
    номера нет и в журнале."""
    e = stack.engine
    uid = await _user(e)
    number = (await _sql(e, "SELECT external_id FROM users WHERE user_id = :uid", uid=uid))[0][0]
    assert (await stack.client.get("/customers/card", params={"number": number})).status_code == 200
    viewed = [(ADMIN, "customer.viewed", number)]
    assert await _entries(stack, search=number) == viewed
    assert await _entries(stack, group="customers") == viewed

    await _sql(e, "UPDATE users SET external_id = 'anon-1' WHERE user_id = :uid", uid=uid)
    assert await _entries(stack, search=number) == []
    assert await _entries(stack, group="customers") == [(ADMIN, "customer.viewed", "anon-1")]
    stored = str(await _sql(e, "SELECT to_jsonb(a) FROM staff_actions a"))
    assert number not in stored


async def test_pages_and_filters(stack):
    await _sql(
        stack.engine,
        "INSERT INTO staff_actions (actor_email, action, target)"
        " SELECT 'a@bank.ru', 'payout.created', '№ ' || n FROM generate_series(1, 120) n",
    )
    seen, before = [], None
    while True:
        params = {"before": before} if before else {}
        page = await _journal(stack, group="money", **params)
        seen += [a["target"] for a in page["actions"]]
        before = page["actions"][-1]["action_id"]
        if not page["more"]:
            break
    assert seen == [f"№ {n}" for n in range(120, 0, -1)]
    assert await _entries(stack, search="№ 77") == [("a@bank.ru", "payout.created", "№ 77")]
    # Знаки шаблонов — просто символы.
    assert await _entries(stack, search="%") == []
    assert await _entries(stack, search=" ADMIN@ ") == [(ADMIN, "session.login", None)]
    assert await _entries(stack, group="sessions", search="a@bank") == []


async def test_only_administrators_read_it(stack, employee):
    second = await employee(SECOND)
    r = await stack.client.patch(
        "/roles/MARKETER/permissions", json={"permissions": {"users": True}}
    )
    assert r.status_code == 200, r.text
    assert (await stack.client.get("/journal", headers=second)).status_code == 403
    assert (await stack.client.get("/journal", params={"group": "all"})).status_code == 422


async def test_every_action_gets_into_the_journal(stack, employee, launch, db_dsn, monkeypatch):
    """Каждый код журнала — от настоящего действия, у каждого поля есть слова."""
    e, client = stack.engine, stack.client

    async def ok(method: str, path: str, **kw) -> dict:
        r = await client.request(method, path, **kw)
        assert r.status_code < 300, (method, path, r.text)
        is_json = r.headers.get("content-type") == "application/json"
        return r.json() if is_json and r.content else {}

    # Учётки: код, его сброс сотрудником и командой.
    second = await employee(SECOND, "ADMIN")
    uid = await _id(stack, SECOND)
    secret = (await ok("POST", "/auth/code/setup", headers=second))["secret"]
    code = login_code.code_at(secret, int(time.time()) // 30)
    pair = await ok("POST", "/auth/code/confirm", headers=second, json={"code": code})
    second = {"Authorization": f"Bearer {pair['access_token']}"}
    assert (await client.get("/auth/me", headers=second)).status_code == 200
    await ok("DELETE", f"/auth/users/{uid}/code")
    monkeypatch.setattr(
        get_settings(), "postgres_dsn", db_dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    )
    assert await asyncio.to_thread(login_code.main, ["reset", SECOND]) == 0
    await ok("PATCH", f"/auth/users/{uid}", json={"full_name": "Второй", "is_active": True})
    pair = await ok("POST", "/auth/login", json={"email": SECOND, "password": EMPLOYEE_PASSWORD})
    second = {"Authorization": f"Bearer {pair['access_token']}"}
    await ok("PATCH", "/roles/ANALYST/permissions", json={"permissions": {"payouts": True}})

    # Кампания: от черновика до архива.
    cid = (await ok("POST", "/campaigns", json=_payload(name="Полный путь")))["campaign_id"]
    now = datetime.now(UTC)
    await ok(
        "PATCH",
        f"/campaigns/{cid}",
        json={
            "name": "Весь путь",
            "target_segment_ids": [5],
            "cashback_rate": "4",
            "min_transaction_amount": "200",
            "budget_total": "20000",
            "start_date": (now - timedelta(hours=1)).isoformat(),
            "end_date": (now + timedelta(days=9)).isoformat(),
            "allowed_channels": ["POS"],
            "require_existing_behavior": True,
            "rate_tiers": [{"min_amount": "1000", "rate": "6"}],
            "daily_limit": "900",
            "max_cashback_per_purchase": "100",
            "max_cashback_per_month": "300",
            "auto_pause": False,
            "rfm_min": 2,
            "rfm_max": 4,
            "control_share": "0.2",
            "mcc_codes": ["5812"],
            "min_tx_amounts": {"5812": "300"},
        },
    )
    seen = (await ok("POST", f"/campaigns/{cid}/submit"))["launch"]["submitted_at"]
    back = {"submitted_at": seen, "reason": "Дорого"}
    await ok("POST", f"/campaigns/{cid}/return", headers=second, json=back)
    await launch(cid)
    changes = f"/campaigns/{cid}/changes"
    for budget, decision, who in (
        (30_000, "approve", second),
        (40_000, "reject", second),
        (40_000, "withdraw", None),
    ):
        asked = await ok("POST", changes, json={"budget_total": budget})
        change = f"{changes}/{asked['changes'][0]['change_id']}"
        if decision == "withdraw":
            await ok("DELETE", change)
        else:
            body = {"reason": "Хватит"} if decision == "reject" else None
            await ok("POST", f"{change}/{decision}", headers=who, json=body)
    for action in ("pause", "activate", "complete"):
        await ok("PATCH", f"/campaigns/{cid}/status", params={"action": action})
    await ok("POST", f"/campaigns/{cid}/archive")
    await ok("POST", f"/campaigns/{cid}/archive")  # второй раз — не событие
    draft = (await ok("POST", "/campaigns", json=_payload()))["campaign_id"]
    await ok("DELETE", f"/campaigns/{draft}")

    exp = await ok("POST", "/experiments", json=_experiment("a", "b"))
    for action in ("start", "stop"):
        await ok("PATCH", f"/experiments/{exp['experiment_id']}/status", params={"action": action})
    limit = {
        "segment_bucket": "premium",
        "min_rate": "1.5",
        "max_rate": "9.5",
        "daily_budget": "123",
        "auto_approve": True,
        "risk_level": "high",
    }
    await ok("PUT", "/ml-limits", json={"global_enabled": False, "limits": [limit]})
    await ok("PUT", "/ml-limits", json={"global_enabled": False, "limits": [limit]})  # то же самое

    # Деньги: два реестра, находка сверки.
    active = await _campaign(e)
    customers = [await _user(e), await _user(e)]
    for customer in customers:
        await _accrual(e, customer, active, "50.00", at=_past(), bought=_past())
    first = (await ok("POST", "/payouts/registers"))["register_id"]
    await ok("POST", f"/payouts/registers/{first}/cancel")
    register = (await ok("POST", "/payouts/registers"))["register_id"]
    await ok("GET", f"/payouts/registers/{register}/file")
    [[refused]] = await _sql(
        e, "SELECT external_id FROM users WHERE user_id = :uid", uid=customers[0]
    )
    await ok("POST", f"/payouts/registers/{register}/confirm", json={"refused": [refused]})
    finding = await _finding(e)
    for action in ("close", "reopen", "retry"):
        reason = "проверка" if action == "close" else None
        body = {"object": "unpaid", "action": action, "targets": [finding], "reason": reason}
        await ok("POST", "/operations/requests", json=body)

    number = str(uuid.UUID(str(customers[1])))
    card = await ok("GET", "/customers/card", params={"number": number})
    erasure = f"/customers/{number}/erasure"
    await ok("POST", erasure, json={"number": card["external_id"], "reason": "заявление 12"})
    await ok("DELETE", erasure)

    await ok("PATCH", f"/auth/users/{uid}", json={"password": "Another-temporary-42"})

    journal, before = [], None
    while True:
        page = await _journal(stack, **({"before": before} if before else {}))
        journal += page["actions"]
        if not page["more"]:
            break
        before = page["actions"][-1]["action_id"]
    codes = [a["action"] for a in journal]
    assert set(codes) == set(ACTIONS)
    assert [codes.count(c) for c in ("campaign.archived", "limits.updated", "limits.switched")] == [
        1,
        1,
        1,
    ]
    assert not [a["title"] for a in journal if a["title"] == a["action"]]
    labels = {c["label"] for a in journal for c in a["changes"]}
    known = {label for label, _ in FIELDS.values()}
    assert labels <= known, labels - known
    by_command = [a for a in journal if a["email"] == "командой"]
    assert [(a["action"], a["target"], a["name"]) for a in by_command] == [
        ("user.code_reset", SECOND, None)
    ]
    notes = {a["action"]: a["note"] for a in journal if a["note"]}
    assert (notes["campaign.returned"], notes["campaign.change_rejected"]) == ("Дорого", "Хватит")
    assert notes["operation.close"] == "проверка"
    assert not {"заявление 12", BOOTSTRAP_PASSWORD, secret, code} & set(notes.values())
    paid = next(a for a in journal if a["action"] == "payout.confirmed")
    assert (paid["target"], [(c["label"], c["now"]) for c in paid["changes"]]) == (
        f"№ {register}",
        [("Сумма", "50.00"), ("Не зачислено клиентам", 1)],
    )
