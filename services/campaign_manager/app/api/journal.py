"""Журнал действий сотрудников — страница администратора (миграция 036).

``GET /journal`` — последние действия, новые сверху. Только роль ADMIN: журнал
показывает и действия тех, кому делегировано управление учётками. Менять и
удалять записи нельзя, поэтому других методов здесь нет.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import ARRAY, String, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session_dep
from app.journal import ACTIONS, FIELDS, GROUPS
from app.schemas import StaffActionItem, StaffChange, StaffJournal
from app.security import require_role

router = APIRouter(prefix="/journal", tags=["journal"])

PAGE = 50

# Клиента запись называет его UUID: номер — тот, что у него сейчас, после
# обезличивания — уже не банковский.
_JOURNAL_SQL = text(
    """
    SELECT * FROM (
        SELECT a.action_id, a.at, a.actor_email AS email, e.full_name AS name, a.action,
               COALESCE(a.target, c.external_id) AS target, a.changes, a.note
          FROM staff_actions a
          LEFT JOIN admin_users e ON e.user_id = a.actor_id
          LEFT JOIN users c
            ON c.user_id = CASE WHEN a.action LIKE 'customer.%' THEN a.target_id::uuid END
         WHERE (CAST(:before AS bigint) IS NULL OR a.action_id < :before)
           AND (CAST(:kinds AS text[]) IS NULL OR split_part(a.action, '.', 1) = ANY (:kinds))
    ) j
     WHERE :search = ''
        OR position(lower(:search) IN lower(concat_ws(' ', email, name, target))) > 0
     ORDER BY action_id DESC
     LIMIT :limit
    """
).bindparams(bindparam("kinds", type_=ARRAY(String)))


def _change(change: dict[str, Any]) -> StaffChange:
    # Поле, для которого слов ещё нет, видно как есть, а не теряется.
    label, kind = FIELDS.get(change["field"], (change["field"], "opaque"))
    return StaffChange.model_validate({**change, "label": label, "kind": kind})


@router.get("", response_model=StaffJournal, dependencies=[Depends(require_role("ADMIN"))])
async def staff_journal(
    group: Literal["staff", "campaigns", "money", "customers", "sessions"] | None = None,
    search: Annotated[
        str, Query(max_length=100, description="employee, campaign, customer number")
    ] = "",
    before: Annotated[int | None, Query(ge=1, description="action_id to continue from")] = None,
    session: AsyncSession = Depends(get_session_dep),
) -> StaffJournal:
    found = await session.execute(
        _JOURNAL_SQL,
        {
            "before": before,
            "kinds": list(GROUPS[group]) if group else None,
            "search": search.replace("\x00", "").strip(),
            "limit": PAGE + 1,
        },
    )
    rows = [dict(row) for row in found.mappings()]
    return StaffJournal(
        actions=[
            StaffActionItem(
                **{**row, "changes": [_change(change) for change in row["changes"]]},
                title=ACTIONS.get(row["action"], row["action"]),
            )
            for row in rows[:PAGE]
        ],
        more=len(rows) > PAGE,
    )
