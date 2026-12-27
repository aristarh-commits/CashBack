"""AccrualEngine — atomic, single-use cashback accrual (stage C: B45, B21, B22, B25, B26).

One PG transaction per accrual, serialised with the refunds of the same purchase
(an advisory lock on ``transaction_id``):

    1. ``SELECT … FROM recommendations … FOR UPDATE`` — the accepted offer.
       It must exist and belong to (user, campaign, MCC); an offer that
       already has an accrual, or a purchase that already has one under any
       offer, is a ``duplicate`` (UNIQUE recommendation_id and transaction_id
       — an offer and a purchase pay at most once); otherwise it must be
       ``ACCEPTED`` before the purchase and not expired at the TRANSACTION
       time.
    2. ``SELECT … FROM cashback_campaigns … FOR NO KEY UPDATE`` — serialises
       the budget and the daily limit of the campaign (without blocking the
       FK checks of offers being written for it).
    3. ``payable_campaigns(user, mcc, amount, transaction_at)`` (migration
       037) — the one definition of "which campaign pays an accepted offer":
       status, archive, date window, category + its minimum, the latest
       consent, budget left, daily limit left, the customer's monthly cap not
       used up. Whom the campaign targets (segment, RFM, control group) was
       settled when the customer accepted and is not asked again.
    4. ``purchase_cashback(campaign, user, mcc, amount, transaction_at)``
       (migration 029) — rate and tiers, cut down to the campaign's caps per
       purchase and per customer a month; 0 → skip. What has been
       returned of the purchase already (``purchase_refunds``) reduces it in
       proportion; a purchase returned in full is ``refunded``: nothing is
       accrued and the offer stays for the next purchase.
    5. daily limit and budget — no partial payout.
    6. INSERT the accrual with its ``recommendation_id``; a conflict on
       transaction_id or on recommendation_id → ``duplicate``, the budget is
       not touched; else ``budget_spent += cashback``;
    7. INSERT the ``cashback.accrued`` event (with recommendation_id /
       transaction_at) into ``event_outbox``: the accrual and its event commit
       together. :class:`app.outbox.OutboxRelay` publishes it.

After the commit (best effort — the ledger is already right):
    8. compare-and-delete the Redis hot-path key
       ``accepted_offers:{user_id}:{mcc_code}``: only while it still holds
       THIS offer (mobile_api may already have written a newer one). Also
       after a duplicate of a consumed offer — a lost DEL is retried by the
       next purchase instead of lingering until the TTL;
    9. ``on_event()`` wakes the relay — without it the event waits for the
       relay's next poll.

A refund (:meth:`AccrualEngine.refund`) is recorded once per ``refund_id``, whether
or not the purchase has an accrual. If it has, the cashback becomes
``original × (amount − returned) / amount`` — always from the original, so that
several partial refunds do not add up their roundings — and the difference goes
back to the budget of the campaign. Of an accrual that is paid already,
``paid_amount`` keeps what the customer got: campaign_manager holds the
difference back from the next payouts.

Infrastructure errors (Postgres / Redis down, deadlock, timeout …) are
raised to the caller: the listener does not commit the Kafka offset and
retries, which is safe because a replay ends in ``duplicate``.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional

import structlog
from prometheus_client import Counter
from sqlalchemy import text

log = structlog.get_logger("accrual")


ACCRUED = Counter(
    "accrual_engine_total",
    "Cashback accrual outcomes",
    ["outcome"],
)


@dataclass
class AccrualResult:
    accrual_id: Optional[uuid.UUID] = None
    cashback_amount: Decimal = Decimal("0")
    skipped_reason: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def accrued(self) -> bool:
        return self.accrual_id is not None


KOPECK = Decimal("0.01")


def after_refund(cashback: Decimal, amount: Decimal, refunded: Decimal) -> Decimal:
    """What is left of ``cashback`` for ``amount`` once ``refunded`` of it is returned."""
    if refunded <= 0:
        return cashback
    if refunded >= amount:
        return Decimal("0")
    return (cashback * (amount - refunded) / amount).quantize(KOPECK, ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# An accrual and a refund of one purchase may meet: without the lock neither
# would see the other's row, and the cashback of a returned purchase would stay.
_LOCK_PURCHASE_SQL = text("SELECT pg_advisory_xact_lock(hashtextextended(:tid, 0))")

_REFUNDED_SQL = text(
    """
    SELECT COALESCE(sum(amount), 0) AS refunded
      FROM purchase_refunds
     WHERE transaction_id = :tid AND user_id = :uid
    """
)

_INSERT_REFUND_SQL = text(
    """
    INSERT INTO purchase_refunds (refund_id, transaction_id, user_id, amount, refunded_at)
    VALUES (:refund_id, :tid, :uid, :amount, :refunded_at)
    ON CONFLICT (refund_id) DO NOTHING
    RETURNING refund_id
    """
)

# Refunds of customers the bank has not loaded, or that were anonymised, are
# none of our business: their purchases cannot have cashback.
_KNOWN_CUSTOMER_SQL = text("SELECT EXISTS (SELECT 1 FROM users WHERE user_id = :uid)")

# More than one row only for accruals older than migration 009. The customer row
# is locked: they must not be anonymised (migration 031) under the refund.
_ACCRUED_FOR_SQL = text(
    """
    SELECT a.accrual_id::text  AS accrual_id,
           a.campaign_id::text AS campaign_id,
           a.user_id::text     AS user_id,
           u.anonymised_at IS NOT NULL AS anonymised
      FROM cashback_accruals a
      JOIN users u USING (user_id)
     WHERE a.transaction_id = :tid
     ORDER BY a.campaign_id
       FOR KEY SHARE OF u
    """
)

# The payout job may be paying this row: its status and amounts are read once
# the lock is ours.
_LOCK_ACCRUAL_SQL = text(
    """
    SELECT transaction_amount, cashback_amount, refunded_cashback
      FROM cashback_accruals
     WHERE accrual_id = :accrual_id
       FOR UPDATE
    """
)

_REDUCE_ACCRUAL_SQL = text(
    """
    UPDATE cashback_accruals
       SET refunded_amount   = :refunded_amount,
           refunded_cashback = refunded_cashback + :returned,
           paid_amount       = CASE WHEN status = 'PAID'
                                    THEN COALESCE(paid_amount, cashback_amount) END,
           cashback_amount   = cashback_amount - :returned
     WHERE accrual_id = :accrual_id
    """
)

_LOCK_OFFER_SQL = text(
    """
    SELECT user_id::text         AS user_id,
           campaign_id::text     AS campaign_id,
           mcc_code,
           response_status::text AS response_status,
           responded_at,
           expires_at
      FROM recommendations
     WHERE recommendation_id = :rid
     FOR UPDATE
    """
)

# Accruals of THIS offer, or of THIS purchase under any offer (or none: a
# row written before migration 009) — either means "already paid".
_PAID_SQL = text(
    """
    SELECT accrual_id::text        AS accrual_id,
           recommendation_id::text AS recommendation_id
      FROM cashback_accruals
     WHERE recommendation_id = :rid OR transaction_id = :tid
    """
)

# NO KEY UPDATE: conflicts with other accruals and status changes of the
# campaign (UPDATE takes the same lock), not with the FOR KEY SHARE that an
# INSERT of an offer referencing the campaign takes for its FK check.
_LOCK_CAMPAIGN_SQL = text(
    """
    SELECT campaign_id::text AS campaign_id
      FROM cashback_campaigns
     WHERE campaign_id = :cid
     FOR NO KEY UPDATE
    """
)

_PAYABLE_SQL = text(
    """
    SELECT budget_total, budget_spent, daily_limit, spent_today
      FROM payable_campaigns(:uid, :mcc, :amount, :at)
     WHERE campaign_id = :cid
    """
)

# Which of those conditions fail: support tells the customer.
_REFUSALS_SQL = text("SELECT payable_refusals(:cid, :uid, :mcc, :amount, :at) AS causes")

_CASHBACK_SQL = text("SELECT purchase_cashback(:cid, :uid, :mcc, :amount, :at) AS cashback")

# No conflict target: the PK, (transaction_id, campaign_id), transaction_id
# (rows with an offer) and recommendation_id are all unique — any of them
# means "already paid".
_INSERT_ACCRUAL_SQL = text(
    """
    INSERT INTO cashback_accruals (
        accrual_id, user_id, campaign_id, recommendation_id, transaction_id,
        mcc_code, transaction_amount, cashback_amount, status, accrued_at,
        transaction_at, refunded_amount, refunded_cashback
    ) VALUES (
        :accrual_id, :user_id, :campaign_id, :recommendation_id, :transaction_id,
        :mcc_code, :transaction_amount, :cashback_amount, 'PENDING', :accrued_at,
        :transaction_at, :refunded_amount, :refunded_cashback
    )
    ON CONFLICT DO NOTHING
    RETURNING accrual_id::text
    """
)

_UPDATE_BUDGET_SQL = text(
    """
    UPDATE cashback_campaigns
       SET budget_spent = budget_spent + :amount
     WHERE campaign_id = :cid
    """
)

# The first reason stays: a replay may find the campaign paused since. A key in
# Redis may outlive its customer, who has been anonymised: nothing is kept then.
_INSERT_REFUSAL_SQL = text(
    """
    INSERT INTO accrual_refusals (
        transaction_id, user_id, campaign_id, recommendation_id, mcc_code,
        amount, transaction_at, reason, causes
    )
    SELECT :tid, u.user_id, :cid, :rid, :mcc, :amount, :at, :reason, :causes
      FROM users u
     WHERE u.user_id = :uid
    ON CONFLICT (transaction_id) DO NOTHING
    """
)

_INSERT_EVENT_SQL = text(
    """
    INSERT INTO event_outbox (topic, event_key, payload)
    VALUES (:topic, :event_key, CAST(:payload AS jsonb))
    """
)

# The offer that covered a purchase, whether or not its Redis key is still
# there: accepted no later than the purchase (whole seconds, as
# _accepted_by) and not expired at it. The latest accept wins, like in Redis,
# where it overwrites the key. A paid offer is returned too: accrue() ends it
# in ``duplicate``, as it does for a key that outlived its offer.
_FIND_OFFER_SQL = text(
    """
    SELECT recommendation_id::text AS recommendation_id,
           campaign_id::text       AS campaign_id
      FROM recommendations
     WHERE user_id = :uid
       AND mcc_code = CAST(:mcc AS bpchar)
       AND response_status = 'ACCEPTED'
       AND date_trunc('second', responded_at) <= :at
       AND expires_at > :at
     ORDER BY responded_at DESC, recommendation_id DESC
     LIMIT 1
    """
)

# KEYS[1] — offer key, ARGV[1] — recommendation_id. Deletes the key only
# while it still holds this offer; a newer offer on the same user×MCC (or a
# value that is not an offer) is left alone.
_RELEASE_OFFER_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
    return 0
end
local ok, offer = pcall(cjson.decode, raw)
if ok and type(offer) == 'table' and offer['recommendation_id'] == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def _same_uuid(a: Any, b: Any) -> bool:
    try:
        return uuid.UUID(str(a)) == uuid.UUID(str(b))
    except ValueError:
        return False


def _accepted_by(offer: Any, transaction_at: datetime) -> bool:
    """Was the offer accepted no later than the purchase?

    ``responded_at`` (mobile_api: ``now()`` of the accept) is compared at
    whole seconds, the precision producers stamp ``transaction_date`` with
    (tx_simulator, the e2e producer): a purchase in the second of the accept
    counts as after it. Unknown acceptance time → no.
    """
    return (
        offer.responded_at is not None
        and offer.responded_at.replace(microsecond=0) <= transaction_at
    )


class AccrualEngine:
    """Idempotent, single-use accrual pipeline."""

    def __init__(
        self,
        db_engine: Any,
        redis_client: Any,
        *,
        accruals_topic: str = "cashback.accrued",
        accepted_offer_key_fmt: str = "accepted_offers:{user_id}:{mcc_code}",
        on_event: Optional[Callable[[], None]] = None,
    ) -> None:
        self._db = db_engine
        self._redis = redis_client
        self._on_event = on_event
        self._accruals_topic = accruals_topic
        self._key_fmt = accepted_offer_key_fmt

    # ------------------------------------------------------------------
    async def find_offer(
        self, *, user_id: str, mcc: str, transaction_at: datetime
    ) -> Optional[tuple[str, str]]:
        """``(recommendation_id, campaign_id)`` of the accepted offer that
        covered the purchase, or ``None``. ``accrue`` still decides."""
        async with self._db.connect() as conn:
            row = (
                await conn.execute(
                    _FIND_OFFER_SQL, {"uid": user_id, "mcc": mcc, "at": transaction_at}
                )
            ).first()
        return None if row is None else (row.recommendation_id, row.campaign_id)

    async def accrue(
        self,
        *,
        user_id: str,
        campaign_id: str,
        recommendation_id: str,
        transaction_id: str,
        mcc: str,
        amount: Decimal,
        transaction_at: datetime,
    ) -> AccrualResult:
        if transaction_at.tzinfo is None:
            raise ValueError("transaction_at must be timezone-aware")
        accrual_id = uuid.uuid4()
        accrued_at = datetime.now(UTC)

        async with self._db.begin() as conn:
            await conn.execute(_LOCK_PURCHASE_SQL, {"tid": transaction_id})

            # ---- 1) the accepted offer, locked --------------------------
            offer = (
                await conn.execute(
                    _LOCK_OFFER_SQL,
                    {"rid": recommendation_id},
                )
            ).first()
            if (
                offer is None
                or not _same_uuid(offer.user_id, user_id)
                or not _same_uuid(offer.campaign_id, campaign_id)
                or offer.mcc_code.strip() != mcc
            ):
                return self._skip("offer_mismatch", recommendation_id=recommendation_id)

            paid = await self._paid(conn, recommendation_id, transaction_id)
            if paid:
                # This offer paid (consumed: its key goes), or this purchase
                # was paid by another offer — then this one stays unpaid.
                result = self._skip(
                    "duplicate",
                    recommendation_id=recommendation_id,
                    transaction_id=transaction_id,
                    accrual_id=paid[0].accrual_id,
                )
                consumed = self._pays_offer(paid, recommendation_id)
            elif offer.response_status != "ACCEPTED":
                return self._skip("offer_not_accepted", status=offer.response_status)
            elif not _accepted_by(offer, transaction_at):
                # Bought before the accept (processed after it: consumer lag,
                # a replay) — the key stays for a later purchase.
                return self._skip(
                    "accepted_after_purchase",
                    responded_at=offer.responded_at and offer.responded_at.isoformat(),
                    transaction_at=transaction_at.isoformat(),
                )
            elif offer.expires_at <= transaction_at:
                return self._skip("offer_expired", expires_at=offer.expires_at.isoformat())
            else:
                result, consumed = await self._accrue_locked(
                    conn,
                    accrual_id=accrual_id,
                    accrued_at=accrued_at,
                    user_id=user_id,
                    campaign_id=campaign_id,
                    recommendation_id=recommendation_id,
                    transaction_id=transaction_id,
                    mcc=mcc,
                    amount=amount,
                    transaction_at=transaction_at,
                )
        # ─── PG transaction commits here ───

        if result.accrued and self._on_event is not None:
            self._on_event()
        if consumed:
            await self._release_offer(user_id, mcc, recommendation_id)
        if result.accrued:
            ACCRUED.labels(outcome="success").inc()
            log.info(
                "accrual_committed",
                accrual_id=str(result.accrual_id),
                user_id=user_id,
                campaign_id=campaign_id,
                recommendation_id=recommendation_id,
                transaction_id=transaction_id,
                cashback=str(result.cashback_amount),
            )
        return result

    # ------------------------------------------------------------------
    async def _accrue_locked(
        self,
        conn: Any,
        *,
        accrual_id: uuid.UUID,
        accrued_at: datetime,
        user_id: str,
        campaign_id: str,
        recommendation_id: str,
        transaction_id: str,
        mcc: str,
        amount: Decimal,
        transaction_at: datetime,
    ) -> tuple[AccrualResult, bool]:
        """Steps 2–7 under the offer lock → (result, offer consumed?)."""
        refunded = Decimal(
            (await conn.execute(_REFUNDED_SQL, {"tid": transaction_id, "uid": user_id})).scalar()
            or 0
        )
        if 0 < refunded >= amount:
            return self._skip("refunded", refunded=str(refunded)), False

        # ---- 2) lock the campaign row: budget + daily limit -----------
        await conn.execute(_LOCK_CAMPAIGN_SQL, {"cid": campaign_id})

        # ---- 3) does the campaign pay at the transaction time? ---------
        purchase = {
            "uid": user_id,
            "mcc": mcc,
            "amount": amount,
            "at": transaction_at,
            "cid": campaign_id,
        }
        campaign = (await conn.execute(_PAYABLE_SQL, purchase)).first()
        if campaign is None:
            causes = (await conn.execute(_REFUSALS_SQL, purchase)).scalar()
            return self._skip("not_eligible", campaign_id=campaign_id, causes=causes or []), False

        # ---- 4) cashback (category + its minimum, rate tiers, caps) -----
        full = Decimal((await conn.execute(_CASHBACK_SQL, purchase)).scalar() or 0)
        cashback = after_refund(full, amount, refunded)
        if cashback <= 0:
            return self._skip("zero_cashback"), False

        # ---- 5) daily limit and budget: all or nothing ------------------
        if campaign.daily_limit is not None and Decimal(campaign.spent_today) + cashback > Decimal(
            campaign.daily_limit
        ):
            return self._skip(
                "daily_limit_reached",
                needed=str(cashback),
                spent_today=str(campaign.spent_today),
                daily_limit=str(campaign.daily_limit),
            ), False
        remaining = Decimal(campaign.budget_total) - Decimal(campaign.budget_spent)
        if cashback > remaining:
            return self._skip(
                "budget_exhausted", remaining=str(remaining), needed=str(cashback)
            ), False

        # ---- 6) the ledger row (one per offer, one per purchase) -------
        inserted = (
            await conn.execute(
                _INSERT_ACCRUAL_SQL,
                {
                    "accrual_id": accrual_id,
                    "user_id": user_id,
                    "campaign_id": campaign_id,
                    "recommendation_id": recommendation_id,
                    "transaction_id": transaction_id,
                    "mcc_code": mcc,
                    "transaction_amount": amount,
                    "cashback_amount": cashback,
                    "accrued_at": accrued_at,
                    # Its month decides when campaign_manager pays (015).
                    "transaction_at": transaction_at,
                    "refunded_amount": refunded,
                    "refunded_cashback": full - cashback,
                },
            )
        ).first()
        if inserted is None:
            # Paid meanwhile — the purchase by another offer (a concurrent
            # replay under a newer key) or this offer by a writer that did not
            # take the offer lock; only in the second case is it consumed.
            paid = await self._paid(conn, recommendation_id, transaction_id)
            result = self._skip(
                "duplicate", transaction_id=transaction_id, recommendation_id=recommendation_id
            )
            return result, self._pays_offer(paid, recommendation_id)

        await conn.execute(_UPDATE_BUDGET_SQL, {"amount": cashback, "cid": campaign_id})
        accrual_id = uuid.UUID(inserted[0])
        event = {
            "accrual_id": str(accrual_id),
            "user_id": user_id,
            "campaign_id": campaign_id,
            "recommendation_id": recommendation_id,
            "transaction_id": transaction_id,
            "mcc_code": mcc,
            "transaction_amount": str(amount),
            "cashback_amount": str(cashback),
            "transaction_at": transaction_at.isoformat(),
            "accrued_at": accrued_at.isoformat(),
        }
        # ---- 7) its event, committed with it ---------------------------
        await conn.execute(
            _INSERT_EVENT_SQL,
            {
                "topic": self._accruals_topic,
                "event_key": user_id,
                "payload": json.dumps(event),
            },
        )
        return AccrualResult(accrual_id=accrual_id, cashback_amount=cashback), True

    # ------------------------------------------------------------------
    async def record_refusal(
        self,
        *,
        transaction_id: str,
        user_id: str,
        campaign_id: Optional[str],
        recommendation_id: Optional[str],
        mcc: str,
        amount: Decimal,
        transaction_at: datetime,
        reason: str,
        causes: list[str],
    ) -> None:
        """Keep why a purchase with an offer was not paid: the customer card of the
        admin panel shows it to support."""
        async with self._db.begin() as conn:
            await conn.execute(
                _INSERT_REFUSAL_SQL,
                {
                    "tid": transaction_id,
                    "uid": user_id,
                    "cid": campaign_id,
                    "rid": recommendation_id,
                    "mcc": mcc,
                    "amount": amount,
                    "at": transaction_at,
                    "reason": reason,
                    "causes": causes,
                },
            )

    # ------------------------------------------------------------------
    async def refund(
        self,
        *,
        refund_id: str,
        transaction_id: str,
        user_id: str,
        amount: Decimal,
        refunded_at: datetime,
    ) -> str:
        """Record a refund and take back the cashback of what was returned.

        ``refund_applied`` — an accrual was reduced; ``refund_recorded`` —
        there is none (yet): ``accrue`` will take the refund into account;
        ``refund_duplicate`` — this refund is known; ``refund_mismatch`` — the
        purchase belongs to another customer, ``refund_unknown_customer`` — to
        nobody we know: nothing is recorded.
        """
        returned_total = Decimal("0")
        async with self._db.begin() as conn:
            await conn.execute(_LOCK_PURCHASE_SQL, {"tid": transaction_id})
            accruals = (await conn.execute(_ACCRUED_FOR_SQL, {"tid": transaction_id})).all()
            if any(row.anonymised for row in accruals):
                # The bank still sends the number the ledger no longer has.
                user_id = accruals[0].user_id
            if any(not _same_uuid(row.user_id, user_id) for row in accruals):
                return "refund_mismatch"
            if (
                not accruals
                and not (await conn.execute(_KNOWN_CUSTOMER_SQL, {"uid": user_id})).scalar()
            ):
                return "refund_unknown_customer"
            recorded = (
                await conn.execute(
                    _INSERT_REFUND_SQL,
                    {
                        "refund_id": refund_id,
                        "tid": transaction_id,
                        "uid": user_id,
                        "amount": amount,
                        "refunded_at": refunded_at,
                    },
                )
            ).first()
            if recorded is None:
                return "refund_duplicate"
            if not accruals:
                return "refund_recorded"
            refunded = Decimal(
                (
                    await conn.execute(_REFUNDED_SQL, {"tid": transaction_id, "uid": user_id})
                ).scalar()
            )
            for row in accruals:
                # The campaign first, as accrue() does.
                await conn.execute(_LOCK_CAMPAIGN_SQL, {"cid": row.campaign_id})
                accrual = (
                    await conn.execute(_LOCK_ACCRUAL_SQL, {"accrual_id": row.accrual_id})
                ).first()
                original = accrual.cashback_amount + accrual.refunded_cashback
                left = after_refund(original, accrual.transaction_amount, refunded)
                returned = accrual.cashback_amount - left
                await conn.execute(
                    _REDUCE_ACCRUAL_SQL,
                    {
                        "accrual_id": row.accrual_id,
                        # More than the purchase cannot be returned.
                        "refunded_amount": min(refunded, accrual.transaction_amount),
                        "returned": returned,
                    },
                )
                await conn.execute(
                    _UPDATE_BUDGET_SQL, {"amount": -returned, "cid": row.campaign_id}
                )
                returned_total += returned
        log.info(
            "refund_applied",
            refund_id=refund_id,
            transaction_id=transaction_id,
            refunded=str(refunded),
            cashback_returned=str(returned_total),
        )
        return "refund_applied"

    @staticmethod
    async def _paid(conn: Any, recommendation_id: str, transaction_id: str) -> list[Any]:
        return list(
            (
                await conn.execute(
                    _PAID_SQL,
                    {"rid": recommendation_id, "tid": transaction_id},
                )
            ).all()
        )

    @staticmethod
    def _pays_offer(paid: list[Any], recommendation_id: str) -> bool:
        return any(_same_uuid(row.recommendation_id, recommendation_id) for row in paid)

    @staticmethod
    def _skip(reason: str, **metadata: Any) -> AccrualResult:
        ACCRUED.labels(outcome=reason).inc()
        return AccrualResult(skipped_reason=reason, metadata=metadata)

    async def _release_offer(self, user_id: str, mcc: str, recommendation_id: str) -> None:
        key = self._key_fmt.format(user_id=user_id, mcc_code=mcc)
        try:
            await self._redis.eval(_RELEASE_OFFER_LUA, 1, key, recommendation_id)
        except Exception as exc:  # noqa: BLE001
            # The offer is paid in PG; the next purchase ends in duplicate
            # and retries this delete.
            log.warning("redis_delete_failed", key=key, error=str(exc))
