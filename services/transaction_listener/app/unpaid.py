"""Pay what the nightly reconciliation found (services/etl/app/reconcile.py).

    python -m app.unpaid list
    python -m app.unpaid pay TRANSACTION_ID [TRANSACTION_ID ...] --by NAME
    python -m app.unpaid pay --all --by NAME

The admin panel does the same on the page "Операции" (app/operations.py); its
journal shows what was paid here too, and by whom (app/journal.py).

A person decides which findings to pay. ``AccrualEngine`` pays them, by the
rules and under the locks of any other purchase: a finding that is paid already
or not payable any more is refused, never paid twice. It counts against the daily
limit of the day of the purchase, not of today. A paid finding leaves
``unpaid_purchases_open`` by itself; ``cashback.accrued`` goes out through the
outbox of the running listener.

Exit code: 0 — everything asked for is paid, 1 — something is not.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from typing import Any, Optional, Sequence

import structlog
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import journal
from app.accrual.engine import AccrualEngine, AccrualResult
from app.clients import build_clients
from app.config import Settings, get_settings

_OPEN_SQL = text(
    """
    SELECT u.transaction_id, u.recommendation_id::text AS recommendation_id,
           u.user_id::text AS user_id, u.campaign_id::text AS campaign_id,
           u.mcc_code::text AS mcc_code, u.amount, u.cashback, u.transaction_at,
           c.name AS campaign, c.status::text AS campaign_status
      FROM unpaid_purchases_open u
      JOIN cashback_campaigns c USING (campaign_id)
     WHERE CAST(:transaction_id AS varchar) IS NULL OR u.transaction_id = :transaction_id
     ORDER BY u.transaction_at, u.transaction_id
    """
)


async def open_findings(db_engine: Any, transaction_id: Optional[str] = None) -> Sequence[Any]:
    """Every open finding, or the one of ``transaction_id``."""
    async with db_engine.connect() as conn:
        return (await conn.execute(_OPEN_SQL, {"transaction_id": transaction_id})).all()


async def pay(engine: AccrualEngine, finding: Any) -> AccrualResult:
    return await engine.accrue(
        user_id=finding.user_id,
        campaign_id=finding.campaign_id,
        recommendation_id=finding.recommendation_id,
        transaction_id=finding.transaction_id,
        mcc=finding.mcc_code,
        amount=finding.amount,
        transaction_at=finding.transaction_at,
    )


def outcome(result: AccrualResult) -> tuple[str, str]:
    """Status and result for the journal."""
    if result.accrued:
        return journal.DONE, f"начислено {result.cashback_amount} ₽"
    return journal.FAILED, f"не начислено: {journal.explain(str(result.skipped_reason))}"


def _describe(finding: Any) -> str:
    return (
        f"{finding.transaction_id}  {finding.transaction_at:%Y-%m-%d %H:%M:%S%z}  "
        f"клиент {finding.user_id}  MCC {finding.mcc_code}  {finding.amount} ₽  "
        f"кэшбэк {finding.cashback} ₽  «{finding.campaign}» ({finding.campaign_status})"
    )


def _show(findings: Sequence[Any]) -> int:
    for finding in findings:
        print(_describe(finding))
    total = sum((finding.cashback for finding in findings), Decimal("0"))
    print(f"Открытых находок: {len(findings)}, кэшбэк по ним: {total} ₽")
    return 0


async def _journal(db_engine: Any, target: str, by: str, status: str, result: str) -> None:
    async with db_engine.begin() as conn:
        await journal.write(
            conn,
            object="unpaid",
            action="retry",
            target=target,
            by=by,
            status=status,
            result=result,
        )


async def _pay_chosen(
    db_engine: Any,
    engine: AccrualEngine,
    findings: Sequence[Any],
    wanted: Optional[list[str]],
    by: str,
) -> int:
    """``wanted=None`` — every open finding."""
    by_id = {finding.transaction_id: finding for finding in findings}
    paid, total, refused = 0, Decimal("0"), 0
    # dict.fromkeys: an id given twice is paid (and reported) once.
    for transaction_id in by_id if wanted is None else dict.fromkeys(wanted):
        finding = by_id.get(transaction_id)
        if finding is None:
            refused += 1
            print(f"{transaction_id}: нет среди открытых находок (оплачена, закрыта или не было)")
            continue
        result = await pay(engine, finding)
        if result.accrued:
            paid += 1
            total += result.cashback_amount
            print(f"{transaction_id}: начислено {result.cashback_amount} ₽")
        else:
            refused += 1
            details = " ".join(f"{key}={value}" for key, value in result.metadata.items())
            print(f"{transaction_id}: не начислено — {result.skipped_reason} {details}".rstrip())
        try:
            await _journal(db_engine, transaction_id, by, *outcome(result))
        except SQLAlchemyError as exc:  # the payment is committed: say it and go on
            print(f"{transaction_id}: в журнал «Операций» не записано — {type(exc).__name__}")
    print(f"Начислено: {paid} на {total} ₽, не начислено: {refused}")
    return 1 if refused else 0


async def run(args: argparse.Namespace, settings: Settings) -> int:
    db_engine, redis = build_clients(settings)
    try:
        findings = await open_findings(db_engine)
        if args.command == "list":
            return _show(findings)
        engine = AccrualEngine(
            db_engine=db_engine,
            redis_client=redis,
            accruals_topic=settings.accruals_topic,
            accepted_offer_key_fmt=settings.accepted_offer_key_fmt,
        )
        wanted = None if args.all else args.transaction_ids
        return await _pay_chosen(db_engine, engine, findings, wanted, args.by)
    finally:
        await redis.aclose()
        await db_engine.dispose()


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.unpaid", description="Находки ночной сверки: показать и оплатить."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="открытые находки")
    pay = commands.add_parser("pay", help="начислить кэшбэк по находкам")
    pay.add_argument("transaction_ids", nargs="*", metavar="TRANSACTION_ID")
    pay.add_argument("--all", action="store_true", help="по всем открытым находкам")
    journal.add_by(pay)
    args = parser.parse_args(argv)
    if args.command == "pay" and bool(args.transaction_ids) == args.all:
        pay.error("укажите TRANSACTION_ID или --all")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    # stdout is the command's answer; the engine's log goes to stderr.
    structlog.configure(logger_factory=structlog.PrintLoggerFactory(sys.stderr))
    return asyncio.run(run(args, get_settings()))


if __name__ == "__main__":
    sys.exit(main())
