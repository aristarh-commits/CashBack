"""Вход на страницу клиента для показа системы — без банка.

В рабочей системе токен клиента выпускает банк, и этих маршрутов нет: пока не
включён ``DEMO_LOGIN``, они отвечают 404. Включают его только на стендах с
придуманными данными (docker compose, demo-значения чарта).

Войти можно лишь под клиентом, которого создал ``scripts/seed_demo_data.py``:
его номер начинается с ``demo_``. Поэтому забытая настройка не откроет данных
настоящих клиентов. Личность проверять незачем — такой клиент ничей.
"""

from __future__ import annotations

import time
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from jose import jwt
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.config import Settings, get_settings
from app.security import ALGORITHM, AUDIENCE, TOKEN_TYPE

TOKEN_TTL_S = 3600
SHOWN_CUSTOMERS = 5


class DemoCustomer(BaseModel):
    external_id: str
    pending_amount: Decimal
    paid_amount: Decimal


class DemoCustomersResponse(BaseModel):
    customers: list[DemoCustomer]


class DemoLoginRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=64, examples=["demo_00000000"])


class DemoLoginResponse(BaseModel):
    access_token: str
    expires_in: int


def _demo_only(settings: Settings = Depends(get_settings)) -> None:
    if not settings.demo_login:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


router = APIRouter(prefix="/v1/demo", tags=["demo"], dependencies=[Depends(_demo_only)])

_IS_DEMO_SQL = r"u.external_id LIKE 'demo\_%' AND u.anonymised_at IS NULL"

# Первыми — те, у кого есть что показать: кэшбэк и ждёт выплаты, и уже выплачен.
_CUSTOMERS_SQL = text(
    rf"""
    SELECT u.external_id, m.pending, m.paid
      FROM users u
      JOIN consented_users USING (user_id)
     CROSS JOIN LATERAL (
            SELECT COALESCE(sum(cashback_amount) FILTER (WHERE status = 'PENDING'), 0)
                       AS pending,
                   COALESCE(sum(COALESCE(paid_amount, cashback_amount))
                                FILTER (WHERE status = 'PAID'), 0) AS paid
              FROM cashback_accruals
             WHERE user_id = u.user_id
     ) m
     WHERE {_IS_DEMO_SQL}
     ORDER BY (m.pending > 0)::int + (m.paid > 0)::int DESC, u.external_id
     LIMIT :limit
    """
)
_CUSTOMER_SQL = text(
    rf"SELECT u.user_id::text AS user_id FROM users u WHERE u.external_id = :external_id AND {_IS_DEMO_SQL}"
)


@router.get("/customers", response_model=DemoCustomersResponse)
async def demo_customers(request: Request) -> DemoCustomersResponse:
    """Несколько клиентов, под которыми удобно показать страницу."""
    async with request.app.state.db_engine.connect() as conn:
        rows = (await conn.execute(_CUSTOMERS_SQL, {"limit": SHOWN_CUSTOMERS})).fetchall()
    return DemoCustomersResponse(
        customers=[
            DemoCustomer(external_id=r.external_id, pending_amount=r.pending, paid_amount=r.paid)
            for r in rows
        ]
    )


@router.post("/login", response_model=DemoLoginResponse)
async def demo_login(
    request: Request,
    payload: DemoLoginRequest,
    settings: Settings = Depends(get_settings),
) -> DemoLoginResponse:
    """Токен демо-клиента по его номеру — такой же, какой выпустил бы банк."""
    async with request.app.state.db_engine.connect() as conn:
        customer = (
            await conn.execute(_CUSTOMER_SQL, {"external_id": payload.external_id.strip()})
        ).first()
    if customer is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="demo customer not found")
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": settings.mobile_jwt_issuer,
            "sub": customer.user_id,
            "aud": AUDIENCE,
            "type": TOKEN_TYPE,
            "iat": now,
            "exp": now + TOKEN_TTL_S,
        },
        settings.mobile_jwt_secret.get_secret_value(),
        algorithm=ALGORITHM,
    )
    return DemoLoginResponse(access_token=token, expires_in=TOKEN_TTL_S)
