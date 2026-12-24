"""Страница «Операции»: что ждёт человека и действия администратора.

``GET /operations``           — ночные задачи, покупки без кэшбэка, отложенные
                                покупки начислений и ETL, журнал действий.
``POST /operations/requests`` — начислить / обработать снова (``retry``) или
                                закрыть с причиной (``close``).

Только роль ADMIN: действие начисляет деньги или закрывает вопрос о них, и
через матрицу прав оно не делегируется.

Само действие исполняет тот, у кого есть для этого код и данные:
transaction_listener — находки и сообщения DLQ, DAG ``cashback_operations`` —
файлы карантина ETL. Очередь — таблица ``operation_requests`` (миграция 023),
она же журнал: строки остаются. Закрыть находку или сообщение можно прямо
здесь, это одна запись в Postgres.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session_dep
from app.schemas import (
    DeadLetter,
    DeadLetters,
    NightlyJob,
    OperationRequest,
    OperationRequestCreate,
    OperationRequestsCreated,
    OperationsOverview,
    Quarantine,
    QuarantineFile,
    SkippedOperation,
    UnpaidFinding,
    UnpaidFindings,
)
from app.security import AuthUser, require_role

log = structlog.get_logger("api.operations")

router = APIRouter(prefix="/operations", tags=["operations"])

ITEMS_SHOWN = 100
REQUESTS_SHOWN = 50
# Пороги алертов в infrastructure/prometheus/alerts.yml; совпадение держит тест.
ETL_STAGE_OVERDUE = timedelta(hours=26)
ML_TRAINING_OVERDUE = timedelta(days=8)

_JOBS_SQL = text(
    """
    SELECT stage AS job, succeeded_at, now() - succeeded_at > :etl AS overdue,
           false AS rejected, CAST(NULL AS varchar) AS outcome
      FROM etl_stage_success
     UNION ALL
    SELECT 'ml_training', max(trained_at), now() - max(trained_at) > :ml,
           bool_or(rejected), max(outcome)
      FROM ml_training_status
    HAVING count(*) > 0
     ORDER BY 1
    """
)
_PENDING_JOIN = """
      LEFT JOIN operation_requests p
        ON p.status = 'PENDING' AND p.object = '{object}' AND p.target = {target}
"""
_UNPAID_SQL = text(
    """
    SELECT u.transaction_id, u.user_id, u.campaign_id, c.name AS campaign_name,
           c.status::text AS campaign_status, u.mcc_code::text AS mcc_code, u.amount,
           u.cashback, u.transaction_at, u.found_at, p.action AS pending
      FROM unpaid_purchases_open u
      JOIN cashback_campaigns c USING (campaign_id)
    """
    + _PENDING_JOIN.format(object="unpaid", target="u.transaction_id")
    + " ORDER BY u.transaction_at, u.transaction_id LIMIT :limit"
)
_UNPAID_TOTAL_SQL = text(
    "SELECT count(*) AS total, COALESCE(sum(cashback), 0) AS cashback FROM unpaid_purchases_open"
)
_LETTERS_SQL = text(
    """
    SELECT d.letter_id, d.message_at, d.source, d.error, d.event, p.action AS pending
      FROM dead_letters_open d
    """
    + _PENDING_JOIN.format(object="dead_letter", target="d.letter_id")
    + " ORDER BY d.message_at, d.partition_id, d.message_offset LIMIT :limit"
)
_LETTERS_TOTAL_SQL = text("SELECT count(*) FROM dead_letters_open")
_FILES_SQL = text(
    """
    SELECT f.file, f.kind, f.entries, f.reasons, p.action AS pending
      FROM etl_quarantine_files f
    """
    + _PENDING_JOIN.format(object="quarantine", target="f.file")
    + " ORDER BY f.file LIMIT :limit"
)
_FILES_TOTAL_SQL = text(
    "SELECT count(*) AS total, COALESCE(sum(entries), 0) AS entries FROM etl_quarantine_files"
)
_REQUEST_COLUMNS = (
    "request_id, object, action, target, reason, requested_by_email, requested_at, "
    "status, result, finished_at"
)
_REQUESTS_SQL = text(
    f"SELECT {_REQUEST_COLUMNS} FROM operation_requests "
    "ORDER BY (status = 'PENDING') DESC, requested_at DESC, request_id LIMIT :limit"
)

# Сначала строка в очереди, потом проверка, что цель ещё открыта: уникальный
# индекс заставит одновременное действие с той же целью дождаться нашего COMMIT.
_CREATE_SQL = text(
    """
    INSERT INTO operation_requests
           (object, action, target, reason, requested_by, requested_by_email)
    SELECT :object, :action, target, :reason, CAST(:user_id AS uuid), :email
      FROM unnest(CAST(:targets AS varchar[])) WITH ORDINALITY AS t (target, n)
     ORDER BY n
    ON CONFLICT (object, target) WHERE status = 'PENDING' DO NOTHING
    RETURNING target, request_id
    """
)
_STILL_OPEN_SQL = {
    "unpaid": text(
        "SELECT transaction_id FROM unpaid_purchases_open WHERE transaction_id = ANY(:targets)"
    ),
    "dead_letter": text("SELECT letter_id FROM dead_letters_open WHERE letter_id = ANY(:targets)"),
    "quarantine": text("SELECT file FROM etl_quarantine_files WHERE file = ANY(:targets)"),
}
_WITHDRAW_SQL = text("DELETE FROM operation_requests WHERE request_id = ANY(:ids)")
# Закрыть можно сразу: кроме Postgres, здесь ничего не нужно.
_CLOSE_SQL = {
    "unpaid": text(
        "UPDATE unpaid_purchases SET dismissed_at = now(), dismiss_reason = :reason "
        "WHERE transaction_id = ANY(:targets) AND dismissed_at IS NULL"
    ),
    "dead_letter": text(
        "INSERT INTO dead_letters_closed "
        "       (topic, partition_id, message_offset, message_at, outcome, reason) "
        "SELECT topic, partition_id, message_offset, message_at, 'dismissed', :reason "
        "  FROM dead_letters_open WHERE letter_id = ANY(:targets) "
        "ON CONFLICT DO NOTHING"
    ),
}
_CLOSED_SQL = text(
    "UPDATE operation_requests SET status = 'DONE', result = 'закрыто', finished_at = now() "
    "WHERE request_id = ANY(:ids)"
)
_CREATED_SQL = text(
    f"SELECT {_REQUEST_COLUMNS} FROM operation_requests "
    "WHERE request_id = ANY(:ids) ORDER BY target"
)


async def _rows(session: AsyncSession, sql: Any, **params: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in (await session.execute(sql, params)).mappings()]


@router.get("", response_model=OperationsOverview)
async def overview(
    session: AsyncSession = Depends(get_session_dep),
    _user: AuthUser = Depends(require_role("ADMIN")),
) -> OperationsOverview:
    [unpaid_total] = await _rows(session, _UNPAID_TOTAL_SQL)
    [files_total] = await _rows(session, _FILES_TOTAL_SQL)
    letters_total: int = (await session.execute(_LETTERS_TOTAL_SQL)).scalar_one()
    unpaid = await _rows(session, _UNPAID_SQL, limit=ITEMS_SHOWN)
    letters = await _rows(session, _LETTERS_SQL, limit=ITEMS_SHOWN)
    files = await _rows(session, _FILES_SQL, limit=ITEMS_SHOWN)
    jobs = await _rows(session, _JOBS_SQL, etl=ETL_STAGE_OVERDUE, ml=ML_TRAINING_OVERDUE)
    requests = await _rows(session, _REQUESTS_SQL, limit=REQUESTS_SHOWN)
    return OperationsOverview(
        jobs=[NightlyJob(**row) for row in jobs],
        unpaid=UnpaidFindings(**unpaid_total, items=[UnpaidFinding(**row) for row in unpaid]),
        dead_letters=DeadLetters(total=letters_total, items=[DeadLetter(**r) for r in letters]),
        quarantine=Quarantine(**files_total, items=[QuarantineFile(**row) for row in files]),
        requests=[OperationRequest(**row) for row in requests],
    )


@router.post(
    "/requests", response_model=OperationRequestsCreated, status_code=status.HTTP_201_CREATED
)
async def request_operations(
    body: OperationRequestCreate,
    session: AsyncSession = Depends(get_session_dep),
    user: AuthUser = Depends(require_role("ADMIN")),
) -> OperationRequestsCreated:
    """Часть целей могли разобрать, пока страница была открыта: такие вернутся в
    ``skipped``. Если не осталось ни одной — 409."""
    wanted = sorted(set(body.targets))  # один порядок — одновременные запросы не взаимоблокируются
    created = {
        row["target"]: row["request_id"]
        for row in await _rows(
            session,
            _CREATE_SQL,
            object=body.object,
            action=body.action,
            targets=wanted,
            reason=body.reason,
            user_id=user.user_id,
            email=user.email,
        )
    }
    still_open = await session.execute(_STILL_OPEN_SQL[body.object], {"targets": sorted(created)})
    accepted: list[str] = sorted(still_open.scalars())
    if not accepted:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="already resolved, or another action is pending",
        )
    skipped = [
        SkippedOperation(target=target, why="not_open" if target in created else "busy")
        for target in wanted
        if target not in accepted
    ]
    withdrawn = [created[item.target] for item in skipped if item.target in created]
    if withdrawn:
        await session.execute(_WITHDRAW_SQL, {"ids": withdrawn})
    ids = [created[target] for target in accepted]
    if body.action == "close" and body.object in _CLOSE_SQL:
        await session.execute(_CLOSE_SQL[body.object], {"targets": accepted, "reason": body.reason})
        await session.execute(_CLOSED_SQL, {"ids": ids})
    requests = await _rows(session, _CREATED_SQL, ids=ids)
    await session.commit()
    log.info(
        "operations_requested",
        object=body.object,
        action=body.action,
        targets=accepted,
        reason=body.reason,
        requested_by=user.user_id,
    )
    return OperationRequestsCreated(
        requests=[OperationRequest(**row) for row in requests], skipped=skipped
    )
