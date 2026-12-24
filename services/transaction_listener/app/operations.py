"""What an administrator asked for on the page "Операции" of the admin panel.

campaign_manager puts a request into ``operation_requests`` (migration 023);
this loop executes those that need the accrual engine, one at a time, oldest
first:

* ``unpaid`` — pay a finding of the nightly reconciliation (``app.unpaid pay``);
* ``dead_letter`` — process a message of the DLQ again (``app.dlq replay``).

Same code as the commands: same rules, same locks, a purchase is paid once.
Requests about the ETL quarantine are the ETL's (DAG ``cashback_operations``);
closing without processing is done by campaign_manager at once.

A request is finished in the transaction that took it, so a crash in between
leaves it pending and it is executed again — then it finds the work done and
says so. An outage leaves it pending too; any other failure is its result.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import structlog
from sqlalchemy import text

from app import unpaid
from app.accrual.engine import AccrualEngine
from app.config import Settings
from app.dlq import DeadLetters
from app.listener import TransactionListener, is_outage

log = structlog.get_logger("operations")

DONE, FAILED = "DONE", "FAILED"

_TAKE_SQL = text(
    """
    SELECT request_id, object, target, requested_by_email
      FROM operation_requests
     WHERE status = 'PENDING' AND action = 'retry' AND object IN ('unpaid', 'dead_letter')
     ORDER BY requested_at, request_id
     LIMIT 1
       FOR UPDATE SKIP LOCKED
    """
)
_FINISH_SQL = text(
    """
    UPDATE operation_requests
       SET status = :status, result = :result, finished_at = now()
     WHERE request_id = :request_id
    """
)
_ACCRUED_SQL = text(
    "SELECT cashback_amount FROM cashback_accruals WHERE transaction_id = :transaction_id"
)
_LETTER_SQL = text(
    """
    SELECT partition_id, message_offset, message_at, source_topic, value
      FROM dead_letters_open
     WHERE topic = :topic AND letter_id = :letter_id
    """
)
_LETTER_OUTCOME_SQL = text(
    """
    SELECT outcome
      FROM dead_letters_closed
     WHERE topic = :topic
       AND partition_id || ':' || message_offset || '@'
               || (EXTRACT(EPOCH FROM message_at) * 1000)::bigint = :letter_id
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
    "not_eligible": "кампания сейчас не подходит клиенту: статус, согласие, сегмент или RFM",
    "zero_cashback": "по правилам кампании кэшбэк равен нулю",
    "daily_limit_reached": "выбран дневной лимит кампании на день покупки",
    "budget_exhausted": "не хватает бюджета кампании",
    "refund_applied": "возврат учтён, кэшбэк уменьшен",
    "refund_recorded": "возврат записан, кэшбэка по покупке нет",
    "refund_duplicate": "возврат уже учтён раньше",
}


def explain(outcome: str) -> str:
    return OUTCOMES.get(outcome, outcome)


class OperationsWorker:
    def __init__(
        self,
        settings: Settings,
        db_engine: Any,
        engine: AccrualEngine,
        listener: TransactionListener,
    ) -> None:
        self._settings = settings
        self._db = db_engine
        self._engine = engine
        self._letters = DeadLetters(settings, db_engine, listener)
        self._stop = asyncio.Event()

    async def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        while not self._stop.is_set():
            if await self.execute_next():
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self._settings.operations_poll_interval_s
                )

    async def execute_next(self) -> bool:
        """The oldest pending request; ``False`` — there is none."""
        async with self._db.begin() as conn:
            request = (await conn.execute(_TAKE_SQL)).one_or_none()
            if request is None:
                return False
            execute = self._pay if request.object == "unpaid" else self._replay
            try:
                status, result = await execute(request.target)
            except Exception as exc:
                if is_outage(exc):
                    raise  # the supervisor retries it after a pause
                log.exception("operation_failed", request_id=str(request.request_id))
                status, result = FAILED, f"ошибка: {type(exc).__name__}: {exc}"
            await conn.execute(
                _FINISH_SQL,
                {
                    "request_id": request.request_id,
                    "status": status,
                    "result": result.replace("\x00", "\ufffd"),
                },
            )
        log.info(
            "operation_finished",
            request_id=str(request.request_id),
            object=request.object,
            target=request.target,
            requested_by=str(request.requested_by_email),
            status=status,
            result=result,
        )
        return True

    # ------------------------------------------------------------------
    async def _pay(self, transaction_id: str) -> tuple[str, str]:
        findings = await unpaid.open_findings(self._db, transaction_id)
        if not findings:
            async with self._db.connect() as conn:
                paid = (
                    await conn.execute(_ACCRUED_SQL, {"transaction_id": transaction_id})
                ).scalar()
            if paid is not None:
                return DONE, f"уже начислено {paid} ₽"
            return FAILED, "находка больше не открыта: закрыта, возвращена или оффер уже оплачен"
        result = await unpaid.pay(self._engine, findings[0])
        if result.accrued:
            return DONE, f"начислено {result.cashback_amount} ₽"
        return FAILED, f"не начислено: {explain(str(result.skipped_reason))}"

    async def _replay(self, letter_id: str) -> tuple[str, str]:
        key = {"topic": self._settings.dlq_topic, "letter_id": letter_id}
        async with self._db.connect() as conn:
            letter = (await conn.execute(_LETTER_SQL, key)).one_or_none()
            outcome = (await conn.execute(_LETTER_OUTCOME_SQL, key)).scalar()
        if letter is None:
            if outcome is None or outcome == "dismissed":
                return FAILED, "сообщения нет среди отложенных: закрыто или не было"
            return DONE, f"уже обработано: {explain(outcome)}"
        try:
            outcome = await self._letters.retry(_record(letter))
        except Exception as exc:
            if is_outage(exc):
                raise
            # It stays among the open ones, as with ``app.dlq replay``.
            log.warning("dead_letter_failed_again", letter_id=letter_id, exc_info=exc)
            return FAILED, f"не обработано снова: {type(exc).__name__}: {exc}"
        return DONE, f"обработано: {explain(outcome)}"


def _record(letter: Any) -> Any:
    """A row of ``dead_letters`` as the Kafka record it is a copy of."""
    at: datetime = letter.message_at
    return SimpleNamespace(
        partition=letter.partition_id,
        offset=letter.message_offset,
        timestamp=round(at.timestamp() * 1000),
        value=letter.value,
        headers=[("dlq.source.topic", letter.source_topic.encode("utf-8"))],
    )
