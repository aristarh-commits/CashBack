"""Одноразовый код при входе — TOTP из приложения-аутентификатора (RFC 6238).

Параметры — те, что понимают все такие приложения: SHA-1, 6 цифр, 30 секунд.
Код соседнего интервала тоже годится: часы телефона могут отставать.

* Ключ лежит в ``admin_users.totp_secret`` зашифрованным ключом из ``JWT_SECRET``:
  копия базы без секретов сервиса кодов не даёт. Сменили ``JWT_SECRET`` — ключи не
  расшифровать, и при следующем входе сотрудники настроят код заново.
* Принятый код второй раз не сработает: ``totp_last_step`` только растёт.
* ``LOGIN_CODE_REQUIRED=false`` отключает код целиком (стенды с демо-данными).

Телефон потерян — код сбрасывает другой сотрудник на странице «Пользователи».
Если сбросить некому::

    python -m app.login_code reset admin@bank.ru
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import quote, urlencode

import structlog
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import journal
from app.config import get_settings
from app.db import make_engine, make_sessionmaker
from app.models import AdminUser

log = structlog.get_logger("login_code")

DIGITS = 6
STEP_SECONDS = 30
ISSUER = "CashBack Admin"


def _cipher() -> Fernet:
    secret = get_settings().jwt_secret.get_secret_value().encode()
    key = hmac.new(secret, b"cashback login code", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def new_secret() -> str:
    """20 случайных байт в base32 — в таком виде ключ вводят в приложение."""
    return base64.b32encode(secrets.token_bytes(20)).decode()


def encrypt(secret: str) -> str:
    return _cipher().encrypt(secret.encode()).decode()


def decrypt(stored: str) -> str | None:
    """``None`` — ключ зашифрован прежним ``JWT_SECRET``."""
    try:
        return _cipher().decrypt(stored.encode()).decode()
    except InvalidToken:
        return None


def code_at(secret: str, step: int) -> str:
    digest = hmac.new(base64.b32decode(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def matching_step(secret: str, code: str, *, now: float | None = None) -> int | None:
    """Интервал, которому принадлежит код: текущий или соседний."""
    current = int(time.time() if now is None else now) // STEP_SECONDS
    found = None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            found = step
    return found


def otpauth_uri(email: str, secret: str) -> str:
    """Содержимое QR-кода."""
    query = urlencode({"secret": secret, "issuer": ISSUER}, quote_via=quote)
    return f"otpauth://totp/{quote(f'{ISSUER}:{email}')}?{query}"


def required(user: AdminUser) -> bool:
    """Сотрудник ещё не настроил код, а без него дальше нельзя."""
    return get_settings().login_code_required and not user.login_code_set


def forget(user: AdminUser) -> None:
    user.totp_secret = user.totp_confirmed_at = user.totp_last_step = None


async def spend(session: AsyncSession, user: AdminUser, secret: str, code: str) -> bool:
    """Принять код. Из двух одновременных входов с одним кодом пройдёт один."""
    step = matching_step(secret, code)
    if step is None:
        return False
    spent = await session.execute(
        update(AdminUser)
        .where(
            AdminUser.user_id == user.user_id,
            or_(AdminUser.totp_last_step.is_(None), AdminUser.totp_last_step < step),
        )
        .values(totp_last_step=step)
        .execution_options(synchronize_session=False)
    )
    return spent.rowcount == 1  # type: ignore[attr-defined]


async def _reset(email: str) -> bool:
    engine = make_engine(get_settings().postgres_dsn)
    try:
        async with make_sessionmaker(engine)() as session:
            user = (
                await session.execute(
                    select(AdminUser)
                    .where(AdminUser.email == email.strip().lower())
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if user is None:
                return False
            forget(user)
            user.token_version += 1
            journal.record(session, None, "user.code_reset", user.email, target_id=user.user_id)
            await session.commit()
            log.warning("login_code_reset", email=user.email, by="command")
            return True
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.login_code")
    commands = parser.add_subparsers(dest="command", required=True)
    reset = commands.add_parser("reset", help="сбросить код: сотрудник настроит его при входе")
    reset.add_argument("email")
    args = parser.parse_args(argv)
    if not asyncio.run(_reset(args.email)):
        print(f"Сотрудника с email {args.email} нет")
        return 1
    print("Код сброшен, прежние сеансы завершены. Новый код сотрудник настроит при входе.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
