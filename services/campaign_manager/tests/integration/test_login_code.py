"""Одноразовый код при входе на настоящем Postgres (app/login_code.py).

Настройка кода, вход с ним, защита от повтора и перебора, сброс другим
сотрудником и командой. Часы ``login_code`` стоят: тест сам переводит их.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app import login_code
from app.config import get_settings
from pydantic import SecretStr

from tests.integration.conftest import BOOTSTRAP_PASSWORD, EMPLOYEE_PASSWORD

pytestmark = pytest.mark.integration

ADMIN = "admin@bank.ru"
SECOND = "second@bank.ru"


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1_800_000_000.0)
    monkeypatch.setattr(login_code, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.fixture
def required(stack, monkeypatch, clock):
    """Код обязателен. ``stack`` вошёл раньше — как сеанс до обновления."""
    monkeypatch.setattr(get_settings(), "login_code_required", True)


def _bearer(pair: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair['access_token']}"}


async def _login(stack, code: str | None = None, *, email=ADMIN, password=BOOTSTRAP_PASSWORD):
    body = {"email": email, "password": password, **({"code": code} if code else {})}
    return await stack.client.post("/auth/login", json=body)


def _code(clock, secret: str, shift: int = 0) -> str:
    return login_code.code_at(secret, int(clock.now) // 30 + shift)


async def _set_up(stack, clock, headers=None) -> tuple[str, dict[str, str]]:
    """Настроить код; возвращает ключ и заголовок продолженного сеанса."""
    r = await stack.client.post("/auth/code/setup", headers=headers)
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    r = await stack.client.post(
        "/auth/code/confirm", headers=headers, json={"code": _code(clock, secret)}
    )
    assert r.status_code == 200, r.text
    clock.now += 30
    return secret, _bearer(r.json())


async def test_without_a_code_only_its_setup_is_available(stack, required):
    # Сеанс, начатый до обновления, — тоже.
    r = await stack.client.get("/campaigns")
    assert (r.status_code, r.json()["detail"]) == (403, "one-time code setup required")
    r = await _login(stack)
    assert r.status_code == 200, r.text
    assert r.json()["must_set_login_code"] is True
    session = _bearer(r.json())
    for url in ("/campaigns", "/auth/users", "/reference/segments"):
        r = await stack.client.get(url, headers=session)
        assert (r.status_code, r.json()["detail"]) == (403, "one-time code setup required"), url
    r = await stack.client.post("/events/token", headers=session)
    assert r.status_code == 403
    me = (await stack.client.get("/auth/me", headers=session)).json()
    assert (me["login_code_set"], me["must_set_login_code"]) == (False, True)


async def test_setup_turns_the_code_on_and_ends_other_sessions(stack, required, clock):
    other = _bearer((await _login(stack)).json())
    r = await stack.client.post("/auth/code/setup")
    first = r.json()["secret"]
    assert first in r.json()["uri"] and "admin%40bank.ru" in r.json()["uri"]
    second = (await stack.client.post("/auth/code/setup")).json()["secret"]
    # Ключ, который показали раньше, больше не годится; ошибка ничего не меняет.
    for code in (_code(clock, first), "000000"):
        r = await stack.client.post("/auth/code/confirm", json={"code": code})
        assert (r.status_code, r.json()["detail"]) == (422, "invalid one-time code")
    r = await stack.client.post("/auth/code/confirm", json={"code": _code(clock, second)})
    assert r.status_code == 200, r.text
    assert r.json()["must_set_login_code"] is False
    session = _bearer(r.json())
    assert (await stack.client.get("/campaigns", headers=session)).status_code == 200
    me = (await stack.client.get("/auth/me", headers=session)).json()
    assert (me["login_code_set"], me["must_set_login_code"]) == (True, False)
    assert (await stack.client.get("/auth/me", headers=other)).status_code == 401
    # Настроенный код с открытым сеансом не заменить.
    r = await stack.client.post("/auth/code/setup", headers=session)
    assert (r.status_code, r.json()["detail"]) == (409, "one-time code is already set up")


async def test_login_asks_for_the_code_only_after_the_right_password(stack, required, clock):
    secret, _ = await _set_up(stack, clock)
    r = await _login(stack, password="wrong-password")
    assert (r.status_code, r.json()["detail"]) == (401, "invalid email or password")
    r = await _login(stack, _code(clock, secret), password="wrong-password")
    assert (r.status_code, r.json()["detail"]) == (401, "invalid email or password")
    r = await _login(stack)
    assert (r.status_code, r.json()["detail"]) == (401, "one-time code required")
    r = await _login(stack, _code(clock, secret, -3))
    assert (r.status_code, r.json()["detail"]) == (401, "invalid one-time code")
    code = _code(clock, secret)
    r = await _login(stack, f"{code[:3]} {code[3:]}")  # так его показывает приложение
    assert r.status_code == 200, r.text
    assert (await stack.client.get("/campaigns", headers=_bearer(r.json()))).status_code == 200


async def test_a_code_works_once(stack, required, clock):
    secret, _ = await _set_up(stack, clock)
    code = _code(clock, secret)
    results = await asyncio.gather(*(_login(stack, code) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [200, 401, 401, 401]
    # Код раньше принятого — тоже: его могли подсмотреть.
    assert (await _login(stack, _code(clock, secret, -1))).status_code == 401
    clock.now += 30
    assert (await _login(stack, _code(clock, secret))).status_code == 200


async def test_guessing_codes_is_throttled_per_account(stack, required, clock):
    """Верный пароль счётчик кодов не сбрасывает, иначе миллион вариантов
    перебирается с одного адреса."""
    secret, _ = await _set_up(stack, clock)
    limit = get_settings().login_max_codes_per_user
    wrong = _code(clock, secret, 100)
    for _ in range(limit):
        assert (await _login(stack, wrong)).status_code == 401
        assert (await _login(stack)).json()["detail"] == "one-time code required"
        await stack.app.state.redis.delete("auth:login_ip:127.0.0.1")
    r = await _login(stack, _code(clock, secret))
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0


async def test_another_employee_resets_a_lost_phone(stack, required, clock, employee, monkeypatch):
    _, admin = await _set_up(stack, clock)
    stack.client.headers.update(admin)
    marketer = await employee(SECOND, "MARKETER")
    _, marketer = await _set_up(stack, clock, marketer)
    users = {u["email"]: u for u in (await stack.client.get("/auth/users")).json()}
    assert users[SECOND]["login_code_set"] is True

    own = f"/auth/users/{users[ADMIN]['user_id']}/code"
    assert (await stack.client.delete(own)).status_code == 409
    r = await stack.client.patch(
        "/roles/MARKETER/permissions", json={"permissions": {"users": True}}
    )
    assert r.status_code == 200, r.text
    assert (await stack.client.delete(own, headers=marketer)).status_code == 403

    r = await stack.client.delete(f"/auth/users/{users[SECOND]['user_id']}/code")
    assert r.status_code == 200 and r.json()["login_code_set"] is False
    assert (await stack.client.get("/campaigns", headers=marketer)).status_code == 401
    r = await _login(stack, email=SECOND, password=EMPLOYEE_PASSWORD)
    assert r.json()["must_set_login_code"] is True


async def test_temporary_password_does_not_let_anyone_set_the_code(stack, required, clock):
    _, admin = await _set_up(stack, clock)
    temporary = "Temporary-pass-42"
    r = await stack.client.post(
        "/auth/users",
        headers=admin,
        json={"email": SECOND, "password": temporary, "full_name": "Second", "role": "ANALYST"},
    )
    assert r.status_code == 201, r.text
    session = _bearer((await _login(stack, email=SECOND, password=temporary)).json())
    r = await stack.client.post("/auth/code/setup", headers=session)
    assert (r.status_code, r.json()["detail"]) == (403, "password change required")


async def test_command_resets_the_last_administrator(
    stack, required, clock, db_dsn, monkeypatch, capsys
):
    _, session = await _set_up(stack, clock)
    monkeypatch.setattr(
        get_settings(), "postgres_dsn", db_dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
    )
    assert await asyncio.to_thread(login_code.main, ["reset", "nobody@bank.ru"]) == 1
    assert await asyncio.to_thread(login_code.main, ["reset", " Admin@bank.ru"]) == 0
    assert "Код сброшен" in capsys.readouterr().out
    assert (await stack.client.get("/campaigns", headers=session)).status_code == 401
    assert (await _login(stack)).json()["must_set_login_code"] is True


async def test_changed_service_key_asks_to_set_the_code_again(stack, required, clock, monkeypatch):
    await _set_up(stack, clock)
    monkeypatch.setattr(
        get_settings(), "jwt_secret", SecretStr("rotated-jwt-secret-0123456789abcdef-xyz")
    )
    r = await _login(stack)
    assert r.status_code == 200, r.text
    assert r.json()["must_set_login_code"] is True
    await _set_up(stack, clock, _bearer(r.json()))
    assert (await _login(stack)).json()["detail"] == "one-time code required"


async def test_turned_off_code_is_not_asked(stack, required, clock, monkeypatch):
    await _set_up(stack, clock)
    monkeypatch.setattr(get_settings(), "login_code_required", False)
    r = await _login(stack)
    assert r.status_code == 200 and r.json()["must_set_login_code"] is False
