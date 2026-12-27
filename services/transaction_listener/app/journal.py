"""The journal of the page "Операции" (``operation_requests``, migration 023).

An administrator's request is a row of it from the start: ``app.operations``
executes the row and writes the result into it. The commands ``app.unpaid`` and
``app.dlq`` need no queue — they are for when its executor is down — so they add
a finished row about what they have just done.

Nobody has checked who ran a command: the name is what ``--by`` said, and the
journal marks it as such, so it cannot pass for the account of an administrator.
"""

from __future__ import annotations

import argparse
from typing import Any, Optional

from sqlalchemy import text

DONE, FAILED = "DONE", "FAILED"
BY_LENGTH = 200

_WRITE_SQL = text(
    """
    INSERT INTO operation_requests
           (object, action, target, reason, requested_by_email, status, result, finished_at)
    VALUES (:object, :action, :target, :reason, :who, :status, :result, now())
    """
)

# Why the engine or the listener did not pay, for the page.
OUTCOMES = {
    "accrued": "кэшбэк начислен",
    "duplicate": "кэшбэк уже начислен раньше",
    "no_offer": "у клиента нет предложения на эту покупку, начислять нечего",
    "bad_offer": "предложение клиента записано с ошибкой",
    "legacy_offer": "предложение принято в старой версии системы",
    "offer_mismatch": "предложение не относится к этой покупке",
    "offer_not_accepted": "клиент не принял предложение",
    "accepted_after_purchase": "предложение принято после покупки",
    "offer_expired": "к моменту покупки предложение истекло",
    "refunded": "покупку вернули целиком",
    "not_eligible": "условия кампании сейчас не выполнены: статус, согласие, сумма, бюджет или предел",
    "zero_cashback": "по правилам кампании кэшбэк равен нулю",
    "daily_limit_reached": "выбран дневной лимит кампании на день покупки",
    "budget_exhausted": "не хватает бюджета кампании",
    "refund_applied": "возврат учтён, кэшбэк уменьшен",
    "refund_recorded": "возврат записан, кэшбэка по покупке нет",
    "refund_unknown_customer": "возврат не записан: такого клиента в системе нет",
    "refund_duplicate": "возврат уже учтён раньше",
}


def explain(outcome: str) -> str:
    return OUTCOMES.get(outcome, outcome)


def printable(value: str) -> str:
    """Text Postgres accepts: it has no NUL, a broken message may."""
    return value.replace("\x00", "\ufffd")


async def write(
    conn: Any,
    *,
    object: str,
    action: str,
    target: str,
    by: str,
    status: str,
    result: str,
    reason: Optional[str] = None,
) -> None:
    await conn.execute(
        _WRITE_SQL,
        {
            "object": object,
            "action": action,
            "target": target,
            "reason": reason,
            "who": f"{by} (командой)",
            "status": status,
            "result": printable(result),
        },
    )


def _name(value: str) -> str:
    name = value.strip()
    if not name or len(name) > BY_LENGTH:
        raise argparse.ArgumentTypeError(f"от 1 до {BY_LENGTH} знаков")
    return name


def add_by(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--by", required=True, type=_name, help="кто это делает: попадёт в журнал «Операций»"
    )
