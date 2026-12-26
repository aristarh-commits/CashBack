"""Одноразовый код (app/login_code.py): алгоритм, шифрование ключа, маршруты.

Вход с кодом на настоящем Postgres — tests/integration/test_login_code.py.
"""

from __future__ import annotations

import base64
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest
from app import login_code
from app.config import Settings, get_settings
from app.models import AdminUser
from app.security import hash_password
from pydantic import SecretStr

from tests.unit.fakes import fake_sessionmaker, sql

# RFC 6238, приложение B: ключ и коды для SHA-1 (последние шесть цифр).
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(
    ("at", "code"),
    [
        (59, "287082"),
        (1111111109, "081804"),
        (1111111111, "050471"),
        (1234567890, "005924"),
        (2000000000, "279037"),
        (20000000000, "353130"),
    ],
)
def test_codes_match_the_rfc(at, code):
    assert login_code.code_at(RFC_SECRET, at // 30) == code
    assert login_code.matching_step(RFC_SECRET, code, now=at) == at // 30


def test_only_the_neighbouring_interval_is_accepted():
    now = 1_800_000_000
    step = now // 30
    accepted = {
        shift
        for shift in range(-4, 5)
        if login_code.matching_step(
            RFC_SECRET, login_code.code_at(RFC_SECRET, step + shift), now=now
        )
    }
    assert accepted == {-1, 0, 1}


def test_secret_is_unreadable_without_the_service_key(monkeypatch):
    secret = login_code.new_secret()
    assert len(base64.b32decode(secret)) == 20
    stored = login_code.encrypt(secret)
    assert secret not in stored and login_code.decrypt(stored) == secret
    monkeypatch.setattr(
        get_settings(), "jwt_secret", SecretStr("another-secret-0123456789abcdef-xyz")
    )
    assert login_code.decrypt(stored) is None


def test_qr_code_carries_the_account_and_the_secret():
    uri = urlsplit(login_code.otpauth_uri("m.sokolova@bank.ru", RFC_SECRET))
    assert (uri.scheme, uri.netloc) == ("otpauth", "totp")
    assert uri.path == "/CashBack%20Admin%3Am.sokolova%40bank.ru"
    assert parse_qs(uri.query) == {"secret": [RFC_SECRET], "issuer": ["CashBack Admin"]}


def test_code_is_required_unless_turned_off(monkeypatch):
    monkeypatch.delenv("LOGIN_CODE_REQUIRED")
    assert Settings().login_code_required is True


# ── Маршруты /auth/* ─────────────────────────────────────────────────────────
PASSWORD = "Str0ng-Passw0rd-1"
PASSWORD_HASH = hash_password(PASSWORD)


@pytest.fixture
def employee(db, monkeypatch) -> AdminUser:
    """Сотрудник без кода, когда код обязателен."""
    monkeypatch.setattr(get_settings(), "login_code_required", True)
    user = AdminUser(
        user_id=uuid.uuid4(),
        email="m.sokolova@bank.ru",
        password_hash=PASSWORD_HASH,
        full_name="Мария Соколова",
        role="ADMIN",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    db.put(user)
    return user


@pytest.fixture
def spent(monkeypatch) -> None:
    """``spend`` без UPDATE: использованный интервал второй раз не годится."""

    async def spend(_session, user, secret, code) -> bool:
        step = login_code.matching_step(secret, code)
        if step is None or step <= (user.totp_last_step or 0):
            return False
        user.totp_last_step = step
        return True

    monkeypatch.setattr(login_code, "spend", spend)


def _login(client, code: str | None = None):
    body = {"email": "m.sokolova@bank.ru", "password": PASSWORD}
    return client.post("/auth/login", json={**body, **({"code": code} if code else {})})


def _bearer(answer) -> dict[str, str]:
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


def _code(secret: str, shift: int = 0) -> str:
    return login_code.code_at(secret, int(time.time()) // 30 + shift)


def _link_app(employee) -> str:
    secret = login_code.new_secret()
    employee.totp_secret = login_code.encrypt(secret)
    employee.totp_confirmed_at = datetime.now(UTC)
    return secret


def test_first_login_opens_only_the_setup(client, employee):
    first = _login(client)
    assert first.status_code == 200 and first.json()["must_set_login_code"] is True
    headers = _bearer(first)
    assert client.get("/auth/me", headers=headers).json()["must_set_login_code"] is True
    refused = client.get("/auth/users", headers=headers)
    assert (refused.status_code, refused.json()["detail"]) == (403, "one-time code setup required")

    # Подтверждать нечего, пока ключ не выдан.
    early = client.post("/auth/code/confirm", headers=headers, json={"code": "123456"})
    assert early.status_code == 409
    key = client.post("/auth/code/setup", headers=headers).json()
    assert key["uri"] == login_code.otpauth_uri(employee.email, key["secret"])
    assert key["secret"] not in employee.totp_secret
    wrong = _code(key["secret"], shift=5)
    assert (
        client.post("/auth/code/confirm", headers=headers, json={"code": wrong}).status_code == 422
    )
    done = client.post("/auth/code/confirm", headers=headers, json={"code": _code(key["secret"])})
    assert done.status_code == 200 and done.json()["must_set_login_code"] is False
    assert client.get("/auth/users", headers=_bearer(done)).status_code == 200
    # Прежний сеанс завершён, а настроить код ещё раз нельзя.
    assert client.get("/auth/me", headers=headers).status_code == 401
    assert client.post("/auth/code/setup", headers=_bearer(done)).status_code == 409


def test_login_with_a_linked_app(client, employee, spent):
    secret = _link_app(employee)
    asked = _login(client)
    assert (asked.status_code, asked.json()["detail"]) == (401, "one-time code required")
    code = _code(secret)
    assert _login(client, code).json()["must_set_login_code"] is False
    again = _login(client, code)
    assert (again.status_code, again.json()["detail"]) == (401, "invalid one-time code")


def test_guessing_is_limited_per_employee(client, redis, employee, spent, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_max_codes_per_user", 2)
    secret = _link_app(employee)
    wrong = _code(secret, shift=5)
    codes = [_login(client, wrong).status_code for _ in range(3)]
    assert codes == [401, 401, 429]
    key = f"auth:login_code:{employee.user_id}"
    assert redis.data[key][1] == "3"
    # Счётчик истёк — верный код его и сбрасывает.
    redis.data.clear()
    assert _login(client, _code(secret)).status_code == 200
    assert key not in redis.data


def test_key_of_an_old_service_secret_is_set_up_again(client, employee):
    _link_app(employee)
    employee.totp_secret = "зашифровано прежним ключом"
    assert _login(client).json()["must_set_login_code"] is True
    assert not employee.login_code_set


def test_colleague_resets_the_code_but_not_the_owner(client, db, auth, employee):
    _link_app(employee)
    # Сбрасывает тот, кто сам вошёл с кодом.
    auth("ADMIN")
    admin = next(u for u in db.rows(AdminUser) if u is not employee)
    _link_app(admin)
    headers = auth("ADMIN")
    own = client.delete(f"/auth/users/{admin.user_id}/code", headers=headers)
    assert own.status_code == 409 and admin.login_code_set
    assert client.delete(f"/auth/users/{uuid.uuid4()}/code", headers=headers).status_code == 404
    reset = client.delete(f"/auth/users/{employee.user_id}/code", headers=headers)
    assert reset.status_code == 200 and reset.json()["login_code_set"] is False
    assert (employee.totp_secret, employee.token_version) == (None, 1)


# ── spend и команда reset ────────────────────────────────────────────────────
@pytest.mark.parametrize("updated", [1, 0])
async def test_spend_takes_a_code_only_if_the_row_was_updated(updated):
    """Два входа с одним кодом: UPDATE второго не находит строку."""

    class Session:
        statements: ClassVar[list] = []

        async def execute(self, stmt):
            self.statements.append(sql(stmt))
            return SimpleNamespace(rowcount=updated)

    user = AdminUser(user_id=uuid.uuid4())
    session = Session()
    assert await login_code.spend(session, user, RFC_SECRET, _code(RFC_SECRET)) is bool(updated)
    assert "totp_last_step IS NULL OR admin_users.totp_last_step <" in session.statements[-1]
    before = len(session.statements)
    assert await login_code.spend(session, user, RFC_SECRET, _code(RFC_SECRET, 5)) is False
    assert len(session.statements) == before


def test_reset_command(db, employee, monkeypatch, capsys):
    class Engine:
        async def dispose(self) -> None: ...

    monkeypatch.setattr(login_code, "make_engine", lambda _dsn: Engine())
    monkeypatch.setattr(login_code, "make_sessionmaker", lambda _engine: fake_sessionmaker(db))
    _link_app(employee)
    assert login_code.main(["reset", " M.Sokolova@bank.ru "]) == 0
    assert (employee.login_code_set, employee.token_version, db.commits) == (False, 1, 1)
    assert "Код сброшен" in capsys.readouterr().out
    assert login_code.main(["reset", "nobody@bank.ru"]) == 1
