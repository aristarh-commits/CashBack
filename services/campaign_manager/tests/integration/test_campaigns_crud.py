"""Integration: CRUD кампаний и пользователей на настоящем Postgres.

Приложение, схема (alembic head) и вход под bootstrap-админом — фикстура
``stack`` (conftest.py). Прежний набор создавал таблицы своим DDL, который
отстал от миграций, и не запускался в CI (B48).

B37 — ``PATCH /campaigns/{id}`` проверяет итоговое состояние черновика
правилами создания, минимумы категорий не теряются, а строка, которая
правилам не отвечает, не роняет список.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.integration


def _payload(**over) -> dict:
    now = datetime.now(UTC)
    return {
        "name": "Test grocery",
        "target_segment_ids": [1, 2, 3],
        "cashback_rate": "3.0",
        "min_transaction_amount": "100.00",
        "budget_total": "10000.00",
        "start_date": (now - timedelta(days=1)).isoformat(),
        "end_date": (now + timedelta(days=30)).isoformat(),
        "allowed_channels": ["POS", "ONLINE"],
        "mcc_codes": ["5411", "5812"],
        **over,
    }


async def _create(client, **over) -> dict:
    r = await client.post("/campaigns", json=_payload(**over))
    assert r.status_code == 201, r.text
    return r.json()


async def _listed(client, cid: str) -> dict:
    r = await client.get("/campaigns")
    assert r.status_code == 200, r.text
    return next(c for c in r.json() if c["campaign_id"] == cid)


async def _sql(engine, sql: str, **params):
    from sqlalchemy import text

    async with engine.begin() as conn:
        result = await conn.execute(text(sql), params)
        return result.fetchall() if result.returns_rows else None


# ── кампании ──────────────────────────────────────────────────────────────────
async def test_create_get_and_status_transitions(stack):
    created = await _create(stack.client)
    cid = created["campaign_id"]
    assert created["status"] == "DRAFT"
    assert created["mcc_codes"] == ["5411", "5812"]

    got = await stack.client.get(f"/campaigns/{cid}")
    assert got.status_code == 200 and got.json()["campaign_id"] == cid

    url = f"/campaigns/{cid}/status"
    r = await stack.client.patch(url, params={"action": "activate"})
    assert (r.status_code, r.json()["current"]) == (200, "ACTIVE")
    r = await stack.client.patch(url, params={"action": "activate"})
    assert r.status_code == 409
    # после активации кампания не правится
    r = await stack.client.patch(f"/campaigns/{cid}", json={"name": "nope"})
    assert r.status_code == 409


async def test_list_filters_by_status(stack):
    cid = (await _create(stack.client))["campaign_id"]
    for status, present in [("DRAFT", True), ("COMPLETED", False)]:
        r = await stack.client.get("/campaigns", params={"status": status})
        assert (cid in {c["campaign_id"] for c in r.json()}) is present


@pytest.mark.parametrize(
    "over",
    [
        {"target_segment_ids": []},
        {"target_segment_ids": [2**31]},  # не INTEGER
        {"cashback_rate": "200"},
        {"budget_total": "0"},
        {"budget_total": "99999999999999.00"},  # не NUMERIC(15,2)
        {"mcc_codes": ["abc"]},
        {"min_tx_amounts": {"5411": "-1"}},
        {"min_tx_amounts": {"5999": "10"}},  # не её категория
        {"rfm_min": 5, "rfm_max": 2},
        {"rate_tiers": [{"min_amount": "0", "rate": "много"}]},
        {
            "rate_tiers": [
                {"min_amount": "0", "rate": "3"},  # пересекаются
                {"min_amount": "100", "rate": "5"},
            ]
        },
    ],
    ids=lambda o: "-".join(o),
)
async def test_invalid_payload_is_422(stack, over):
    r = await stack.client.post("/campaigns", json=_payload(**over))
    assert r.status_code == 422, r.text


async def test_draft_edit_keeps_category_minimums(stack):
    """Правка имени и набора категорий не трогает минимумы, которых патч не
    прислал; сами минимумы меняются и без ``mcc_codes`` (раньше — молча нет)."""
    client = stack.client
    created = await _create(client, min_tx_amounts={"5812": "700"})
    cid = created["campaign_id"]
    minimums = {"5411": "100.00", "5812": "700.00"}
    # мастер правит черновик из списка — минимумы должны быть и в нём
    assert (await _listed(client, cid))["min_tx_amounts"] == minimums

    async def patch(**body) -> dict:
        r = await client.patch(f"/campaigns/{cid}", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    body = await patch(name="Edited", cashback_rate="7.5")
    assert (body["name"], float(body["cashback_rate"])) == ("Edited", 7.5)
    assert body["min_tx_amounts"] == minimums
    # новая категория берёт общий минимум, прежняя хранит свой
    body = await patch(mcc_codes=["5812", "5912"])
    assert body["min_tx_amounts"] == {"5812": "700.00", "5912": "100.00"}
    # общий минимум меняется у тех, у кого нет своего
    body = await patch(min_transaction_amount="50")
    assert body["min_tx_amounts"] == {"5812": "700.00", "5912": "50.00"}
    # только минимумы: набор категорий прежний
    body = await patch(min_tx_amounts={"5912": "300"})
    assert body["min_tx_amounts"] == {"5812": "50.00", "5912": "300.00"}
    assert sorted(body["mcc_codes"]) == ["5812", "5912"]


@pytest.mark.parametrize(
    "patch, reason",
    [
        ({"name": None}, "name"),
        ({"budget_total": None}, "budget_total"),
        ({"start_date": None}, "start_date"),
        ({"mcc_codes": None}, "mcc_codes"),
        ({"allowed_channels": None}, "allowed_channels"),
        ({"rfm_min": 5}, "rfm_min must be ≤ rfm_max"),  # rfm_max = 3 в черновике
        ({"daily_limit": "20000"}, "daily_limit must not exceed budget_total"),
        ({"min_tx_amounts": {"5999": "10"}}, "not in mcc_codes"),
        ({"budget_total": "99999999999999.00"}, "budget_total"),
        ({"end_date": "2020-01-01T00:00:00"}, "end_date must be strictly after"),
    ],
    ids=lambda v: "-".join(v) if isinstance(v, dict) else "",
)
async def test_bad_patch_is_422_and_changes_nothing(stack, patch, reason):
    before = await _create(stack.client, rfm_min=1, rfm_max=3)
    cid = before["campaign_id"]
    r = await stack.client.patch(f"/campaigns/{cid}", json=patch)
    assert r.status_code == 422, r.text
    assert reason in r.json()["detail"]
    after = (await stack.client.get(f"/campaigns/{cid}")).json()
    assert {k: after[k] for k in ("name", "rfm_min", "rfm_max", "daily_limit")} == {
        k: before[k] for k in ("name", "rfm_min", "rfm_max", "daily_limit")
    }


async def test_optional_fields_can_be_cleared(stack):
    cid = (
        await _create(stack.client, daily_limit="500", rfm_min=2, rate_tiers=[{"rate": "4.00"}])
    )["campaign_id"]
    cleared = {
        "daily_limit": None,
        "rfm_min": None,
        "rate_tiers": None,
        "min_transaction_amount": None,
    }
    r = await stack.client.patch(f"/campaigns/{cid}", json=cleared)
    assert r.status_code == 200, r.text
    assert {k: r.json()[k] for k in cleared} == cleared
    assert r.json()["min_tx_amounts"] == {}


async def test_date_without_timezone_is_utc(stack):
    """naive end_date против aware start_date в БД — было 500."""
    cid = (await _create(stack.client))["campaign_id"]
    r = await stack.client.patch(f"/campaigns/{cid}", json={"end_date": "2099-01-01T00:00:00"})
    assert r.status_code == 200, r.text
    ((end,),) = await _sql(stack.engine, "SELECT end_date FROM cashback_campaigns")
    assert end == datetime(2099, 1, 1, tzinfo=UTC)


async def test_rate_tiers_reach_calculate_cashback(stack):
    cid = (
        await _create(
            stack.client,
            min_transaction_amount=None,
            rate_tiers=[
                {"min_amount": "0", "max_amount": "1000", "rate": "4"},
                {"min_amount": "1000", "rate": "10"},
            ],
        )
    )["campaign_id"]
    ((cashback,),) = await _sql(
        stack.engine, "SELECT calculate_cashback(CAST(:c AS uuid), '5411', 1500)", c=cid
    )
    assert cashback == 90  # 1000 × 4 % + 500 × 10 %


async def test_cashback_caps_are_stored_applied_and_cleared(stack):
    caps = {"max_cashback_per_purchase": "2000.00", "max_cashback_per_month": "5000.00"}
    created = await _create(stack.client, min_transaction_amount=None, **caps)
    cid = created["campaign_id"]
    assert {k: created[k] for k in caps} == caps
    assert {k: (await _listed(stack.client, cid))[k] for k in caps} == caps
    ((cashback,),) = await _sql(
        stack.engine, "SELECT calculate_cashback(CAST(:c AS uuid), '5411', 1000000)", c=cid
    )
    assert cashback == 2000

    # предел месяца меньше предела за покупку — та же проверка, что при создании
    r = await stack.client.patch(f"/campaigns/{cid}", json={"max_cashback_per_month": "100"})
    assert r.status_code == 422, r.text
    assert "max_cashback_per_purchase must not exceed" in r.text

    r = await stack.client.patch(f"/campaigns/{cid}", json=dict.fromkeys(caps))
    assert r.status_code == 200, r.text
    assert {k: r.json()[k] for k in caps} == dict.fromkeys(caps)
    assert (await _create(stack.client))["max_cashback_per_purchase"] is None


async def test_a_row_breaking_the_rules_does_not_break_the_list(stack):
    """Ответ проверялся правилами ввода: одна такая строка — 500 на весь список."""
    ok, bad = [(await _create(stack.client, name=n))["campaign_id"] for n in ("ok", "bad")]
    await _sql(
        stack.engine,
        """
        UPDATE cashback_campaigns
           SET rfm_min = 5, rfm_max = 1, target_segment_ids = '{}'
         WHERE campaign_id = CAST(:c AS uuid)""",
        c=bad,
    )
    assert (await _listed(stack.client, bad))["rfm_min"] == 5
    assert (await _listed(stack.client, ok))["name"] == "ok"


# ── пользователи и роли ───────────────────────────────────────────────────────
async def _user(stack, role: str, password: str) -> tuple[str, str]:
    email = f"{role.lower()}-{uuid.uuid4().hex[:6]}@bank.ru"
    r = await stack.client.post(
        "/auth/users",
        json={"email": email, "password": password, "full_name": role.title(), "role": role},
    )
    assert r.status_code == 201, r.text
    assert r.json()["must_change_password"] is True
    return r.json()["user_id"], email


async def _login(stack, email: str, password: str):
    return await stack.client.post(
        "/auth/login", headers={"Authorization": ""}, json={"email": email, "password": password}
    )


async def _bearer(stack, email: str, temporary: str) -> dict:
    """Вход с временным паролем и обязательная смена → рабочий токен."""
    pair = (await _login(stack, email, temporary)).json()
    assert pair["must_change_password"] is True
    r = await stack.client.post(
        "/auth/change-password",
        headers={"Authorization": f"Bearer {pair['access_token']}"},
        json={"current_password": temporary, "new_password": f"own-{uuid.uuid4().hex}"},
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_role_matrix(stack):
    """401 без токена; ANALYST читает, но не меняет; MARKETER меняет."""
    client = stack.client
    anon = {"Authorization": ""}
    assert (await client.get("/campaigns", headers=anon)).status_code == 401
    r = await client.post("/campaigns", json=_payload(), headers=anon)
    assert r.status_code == 401

    temporary = "Temporary-pass-1"
    _, email = await _user(stack, "ANALYST", temporary)
    analyst = await _bearer(stack, email, temporary)
    assert (await client.get("/campaigns", headers=analyst)).status_code == 200
    r = await client.post("/campaigns", json=_payload(), headers=analyst)
    assert r.status_code == 403
    assert (await client.get("/auth/users", headers=analyst)).status_code == 403

    _, email = await _user(stack, "MARKETER", temporary)
    marketer = await _bearer(stack, email, temporary)
    r = await client.post("/campaigns", json=_payload(), headers=marketer)
    assert r.status_code == 201, r.text
    r = await client.patch(
        f"/campaigns/{r.json()['campaign_id']}/status",
        params={"action": "activate"},
        headers=marketer,
    )
    assert r.status_code == 200, r.text


async def test_user_management_lifecycle(stack):
    client = stack.client
    uid, email = await _user(stack, "ANALYST", "Temporary-pass-1")
    r = await client.post(
        "/auth/users",
        json={"email": email.upper(), "password": "Temporary-pass-1", "full_name": "Дубль"},
    )
    assert r.status_code == 409

    r = await client.patch(f"/auth/users/{uid}", json={"role": "MARKETER"})
    assert (r.status_code, r.json()["role"]) == (200, "MARKETER")
    r = await client.patch(f"/auth/users/{uid}", json={"is_active": None})
    assert r.status_code == 422  # было 500 (NOT NULL)
    r = await client.patch(f"/auth/users/{uid}", json={"is_active": False})
    assert r.status_code == 200
    assert (await _login(stack, email, "Temporary-pass-1")).status_code == 401

    me = (await client.get("/auth/me")).json()["user_id"]
    r = await client.patch(f"/auth/users/{me}", json={"is_active": False})
    assert r.status_code == 409


async def test_experiment_dates(stack):
    variants = [{"name": n, "traffic_weight": 0.5, "strategy_class": "SVDRanker"} for n in "AB"]
    body = {
        "name": "exp",
        "target_metric": "acceptance_rate",
        "variants": variants,
        "start_date": "2099-01-02T00:00:00",
    }
    r = await stack.client.post("/experiments", json={**body, "end_date": "2099-01-01T00:00:00Z"})
    assert r.status_code == 422, r.text
    r = await stack.client.post("/experiments", json={**body, "end_date": "2099-01-03T00:00:00Z"})
    assert r.status_code == 201, r.text
