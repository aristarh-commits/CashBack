"""Реестры выплат: кому и сколько перевести и что из этого зачислено (миграция 035).

* ``GET  /payouts`` — сколько накопилось к выплате и прошлые реестры;
* ``POST /payouts/registers`` — сформировать реестр;
* ``GET  /payouts/registers/{id}/file`` — файл для банка: клиент и сумма;
* ``POST /payouts/registers/{id}/confirm`` — деньги зачислены; кому банк отказал,
  перечисляют, и их кэшбэк войдёт в следующий реестр;
* ``POST /payouts/registers/{id}/cancel`` — файл в банк не ушёл, реестр не нужен.

В реестр входит всё начисленное за покупки до 1-го числа текущего месяца. Статус
кампании, согласие и бюджет не проверяются — они решали, начислять ли;
начисленное уже должны. Полностью возвращённая покупка (кэшбэк стал 0) остаётся
PENDING: выплачивать по ней нечего.

Покупку могли вернуть после выплаты (миграция 021): переплаченное — долг клиента,
сумма ``paid_amount - cashback_amount`` по его выплатам. Реестр удерживает его из
новых начислений. Открытый реестр один, поэтому один долг дважды не удержат.

Клиенту кэшбэк «выплачен» с подтверждения. Суммы реестра при этом не
пересчитываются: банк перевёл то, что в файле. Если за это время покупку вернули,
разница станет долгом.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import journal
from app.config import get_settings
from app.db import get_session_dep
from app.payout_calendar import month_start, next_month
from app.rbac import require_permission
from app.schemas import (
    NextPayout,
    PayoutConfirmation,
    PayoutDue,
    PayoutRegister,
    PayoutsOverview,
)
from app.security import AuthUser

log = structlog.get_logger("api.payouts")

router = APIRouter(prefix="/payouts", tags=["payouts"])

_can_pay = require_permission("payouts")

REGISTERS_SHOWN = 24
CURRENCY = "RUB"

# Время покупки неизвестно только у начислений до миграции 015 — берём время
# начисления. held — сколько удержать из этого начисления, amount — что осталось.
_SPLIT = """
    WITH due AS MATERIALIZED (
        SELECT accrual_id, user_id, cashback_amount
          FROM cashback_accruals
         WHERE status = 'PENDING'
           AND cashback_amount > 0
           AND COALESCE(transaction_at, accrued_at) < :month_start
           {lock}
    ), debt AS (
        SELECT user_id, sum(paid_amount - cashback_amount) AS owed
          FROM cashback_accruals
         WHERE paid_amount IS NOT NULL
         GROUP BY user_id
    ), held AS (
        SELECT due.*,
               GREATEST(0.00, LEAST(
                   due.cashback_amount,
                   COALESCE(debt.owed, 0) - COALESCE(sum(due.cashback_amount) OVER (
                       PARTITION BY due.user_id ORDER BY due.accrual_id
                       ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0)
               )) AS held
          FROM due
          LEFT JOIN debt USING (user_id)
    ), split AS (
        SELECT accrual_id, user_id, cashback_amount - held AS amount, held FROM held
    )
"""
_TOTALS = """
    SELECT count(*) FILTER (WHERE amount > 0) AS customers,
           COALESCE(sum(purchases), 0)        AS purchases,
           COALESCE(sum(amount), 0.00)        AS amount,
           COALESCE(sum(held), 0.00)          AS held
      FROM (SELECT user_id, count(*) AS purchases, sum(amount) AS amount, sum(held) AS held
              FROM {lines}
             GROUP BY user_id) per_customer
"""
_DUE_SQL = text(_SPLIT.format(lock="") + _TOTALS.format(lines="split"))
_NEXT_SQL = text(
    """
    SELECT COALESCE(sum(cashback_amount), 0.00) FROM cashback_accruals
     WHERE status = 'PENDING' AND COALESCE(transaction_at, accrued_at) >= :month_start
    """
)
_REGISTERS_SQL = """
    SELECT r.*, made.full_name AS created_by_name, closed.full_name AS closed_by_name
      FROM payout_registers r
      LEFT JOIN admin_users made   ON made.user_id   = r.created_by
      LEFT JOIN admin_users closed ON closed.user_id = r.closed_by
"""
_LATEST_SQL = text(_REGISTERS_SQL + " ORDER BY r.register_id DESC LIMIT :limit")
_REGISTER_SQL = text(_REGISTERS_SQL + " WHERE r.register_id = :id")
_CREATE_SQL = text(
    """
    INSERT INTO payout_registers (purchased_before, created_by)
    VALUES (:month_start, :employee) RETURNING register_id
    """
)
# FOR UPDATE ждёт возврат, который сейчас уменьшает начисление.
_LINES_SQL = text(
    _SPLIT.format(lock="FOR UPDATE")
    + """
    INSERT INTO payout_register_lines (register_id, accrual_id, amount, held)
    SELECT :id, accrual_id, amount, held FROM split
    """
)
_SUM_UP_SQL = text(
    "UPDATE payout_registers SET (customers, purchases, amount, held) = ("
    + _TOTALS.format(
        lines="""(SELECT a.user_id, l.amount, l.held
                    FROM payout_register_lines l JOIN cashback_accruals a USING (accrual_id)
                   WHERE l.register_id = :id) l"""
    )
    + ") WHERE register_id = :id RETURNING purchases"
)
_FILE = """
    SELECT u.external_id AS customer, sum(l.amount) AS amount
      FROM payout_register_lines l
      JOIN cashback_accruals a USING (accrual_id)
      JOIN users u USING (user_id)
     WHERE l.register_id = :id
     GROUP BY u.user_id
    HAVING sum(l.amount) > 0
"""
_FILE_SQL = text(_FILE + " ORDER BY customer")
_CLOSE_SQL = text(
    """
    UPDATE payout_registers SET status = :status, closed_by = :employee, closed_at = now()
     WHERE register_id = :id AND status = 'OPEN' RETURNING register_id
    """
)
_NOT_IN_FILE_SQL = text(
    f"""
    SELECT asked.customer FROM unnest(CAST(:refused AS text[])) AS asked (customer)
     WHERE asked.customer NOT IN (SELECT customer FROM ({_FILE}) file)
     ORDER BY 1
    """
)
_CREDIT_SQL = text(
    """
    UPDATE payout_register_lines l
       SET credited = u.external_id <> ALL (CAST(:refused AS text[]))
      FROM cashback_accruals a
      JOIN users u USING (user_id)
     WHERE l.register_id = :id AND a.accrual_id = l.accrual_id
    """
)
_PAID_SQL = text(
    """
    UPDATE cashback_accruals a
       SET status = 'PAID', paid_at = now(),
           paid_amount = CASE WHEN l.amount <> a.cashback_amount THEN l.amount END
      FROM payout_register_lines l
     WHERE l.register_id = :id AND l.credited
       AND a.accrual_id = l.accrual_id AND a.status = 'PENDING'
    """
)
_REFUSED_SQL = text(
    f"""
    UPDATE payout_registers
       SET (refused_customers, refused_amount) = (
               SELECT count(*), COALESCE(sum(amount), 0) FROM ({_FILE}) file
                WHERE customer = ANY (CAST(:refused AS text[])))
     WHERE register_id = :id
    """
)
_DROP_LINES_SQL = text("UPDATE payout_register_lines SET credited = false WHERE register_id = :id")


def _timezone() -> ZoneInfo:
    return ZoneInfo(get_settings().cashback_payout_timezone)


def _register(row: Any) -> PayoutRegister:
    paid_on = row["purchased_before"].astimezone(_timezone()).date()
    return PayoutRegister(**row, payout_date=paid_on)


async def _read(session: AsyncSession, register_id: int) -> PayoutRegister:
    found = (await session.execute(_REGISTER_SQL, {"id": register_id})).mappings().first()
    if found is None:
        raise HTTPException(status_code=404, detail="register not found")
    return _register(found)


def _record(
    session: AsyncSession, user: AuthUser, what: str, register: PayoutRegister, **facts: Any
) -> None:
    journal.record(
        session,
        user,
        f"payout.{what}",
        f"№ {register.register_id}",
        target_id=register.register_id,
        changes=journal.diff({}, facts),
    )


async def _close(session: AsyncSession, register_id: int, outcome: str, user: AuthUser) -> None:
    """Закрывает реестр один сотрудник: второй дождётся первого и получит 409."""
    closed = await session.execute(
        _CLOSE_SQL, {"id": register_id, "status": outcome, "employee": user.user_id}
    )
    if closed.first() is None:
        register = await _read(session, register_id)
        raise HTTPException(
            status_code=409, detail=f"the register is already closed (status={register.status})"
        )


@router.get("", response_model=PayoutsOverview)
async def overview(
    session: AsyncSession = Depends(get_session_dep), _user: AuthUser = Depends(_can_pay)
) -> PayoutsOverview:
    tz, now = _timezone(), datetime.now(UTC)
    month = {"month_start": month_start(now, tz)}
    latest = (await session.execute(_LATEST_SQL, {"limit": REGISTERS_SHOWN})).mappings()
    registers = [_register(row) for row in latest]
    due = None
    if not any(r.status == "OPEN" for r in registers):
        due = PayoutDue(**(await session.execute(_DUE_SQL, month)).mappings().one())
    return PayoutsOverview(
        due=due,
        next=NextPayout(
            payout_date=next_month(now.astimezone(tz).date()),
            amount=(await session.execute(_NEXT_SQL, month)).scalar_one(),
        ),
        registers=registers,
    )


@router.post("/registers", response_model=PayoutRegister, status_code=status.HTTP_201_CREATED)
async def create_register(
    session: AsyncSession = Depends(get_session_dep), user: AuthUser = Depends(_can_pay)
) -> PayoutRegister:
    before = month_start(datetime.now(UTC), _timezone())
    try:
        register_id: int = (
            await session.execute(_CREATE_SQL, {"month_start": before, "employee": user.user_id})
        ).scalar_one()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=409, detail="another register waits for its confirmation"
        ) from exc
    await session.execute(_LINES_SQL, {"id": register_id, "month_start": before})
    if not (await session.execute(_SUM_UP_SQL, {"id": register_id})).scalar_one():
        await session.rollback()
        raise HTTPException(status_code=409, detail="nothing to pay yet")
    register = await _read(session, register_id)
    _record(session, user, "created", register, clients=register.customers, amount=register.amount)
    await session.commit()
    log.info(
        "payout_register_created",
        register_id=register_id,
        customers=register.customers,
        amount=str(register.amount),
        held_for_refunds=str(register.held),
        by=user.user_id,
    )
    return register


@router.get(
    "/registers/{register_id}/file",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}}, "description": "customer,amount,currency"}},
)
async def register_file(
    register_id: int,
    session: AsyncSession = Depends(get_session_dep),
    user: AuthUser = Depends(_can_pay),
) -> Response:
    register = await _read(session, register_id)
    if register.status == "CANCELLED":
        # По такому файлу клиентам заплатили бы второй раз.
        raise HTTPException(status_code=409, detail="the register is cancelled")
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(("customer", "amount", "currency"))
    rows = await session.execute(_FILE_SQL, {"id": register_id})
    writer.writerows((row.customer, row.amount, CURRENCY) for row in rows)
    _record(session, user, "downloaded", register)
    await session.commit()
    log.info("payout_file_downloaded", register_id=register_id, by=user.user_id)
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="payout-{register_id}.csv"'},
    )


@router.post("/registers/{register_id}/confirm", response_model=PayoutRegister)
async def confirm_register(
    register_id: int,
    body: PayoutConfirmation,
    session: AsyncSession = Depends(get_session_dep),
    user: AuthUser = Depends(_can_pay),
) -> PayoutRegister:
    which = {"id": register_id, "refused": sorted(set(body.refused))}
    await _close(session, register_id, "CONFIRMED", user)
    unknown: list[str] = list((await session.execute(_NOT_IN_FILE_SQL, which)).scalars())
    if unknown:
        await session.rollback()
        raise HTTPException(
            status_code=422,
            detail={"message": "not in the file", "customers": unknown[:20], "total": len(unknown)},
        )
    await session.execute(_CREDIT_SQL, which)
    await session.execute(_PAID_SQL, {"id": register_id})
    await session.execute(_REFUSED_SQL, which)
    register = await _read(session, register_id)
    _record(
        session,
        user,
        "confirmed",
        register,
        amount=register.amount - register.refused_amount,
        not_credited=register.refused_customers or None,
    )
    await session.commit()
    log.info(
        "payout_register_confirmed",
        register_id=register_id,
        amount=str(register.amount - register.refused_amount),
        refused_customers=register.refused_customers,
        by=user.user_id,
    )
    return register


@router.post("/registers/{register_id}/cancel", response_model=PayoutRegister)
async def cancel_register(
    register_id: int,
    session: AsyncSession = Depends(get_session_dep),
    user: AuthUser = Depends(_can_pay),
) -> PayoutRegister:
    await _close(session, register_id, "CANCELLED", user)
    await session.execute(_DROP_LINES_SQL, {"id": register_id})
    register = await _read(session, register_id)
    _record(session, user, "cancelled", register)
    await session.commit()
    log.info("payout_register_cancelled", register_id=register_id, by=user.user_id)
    return register
