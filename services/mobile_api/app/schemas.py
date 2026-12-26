"""Pydantic v2 schemas for the Mobile BFF (chapter 3.2, table 22)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
class CashbackCaps(BaseModel):
    """Больше этого по предложению не заплатят; null — предела нет."""

    max_cashback_per_purchase: Decimal | None = None
    # На клиента по кампании, за покупки одного месяца.
    max_cashback_per_month: Decimal | None = None


class MobileRecommendation(CashbackCaps):
    """Mobile-friendly recommendation payload — no model internals."""

    recommendation_id: uuid.UUID | None = None
    mcc_code: str
    category_name: str
    category_icon_url: str
    cashback_rate: str = Field(examples=["5%"])
    expires_at: datetime | None = None
    terms_summary: str = Field(max_length=140)
    deeplink: str
    campaign_id: uuid.UUID | None = None
    campaign_name: str | None = None
    # B52: отложенный клиентом оффер, срок SNOOZE которого прошёл, —
    # «напоминание» (та же строка recommendations, что и при первом показе).
    resurfaced: bool = False


class MobileRecommendationsResponse(BaseModel):
    user_id: uuid.UUID
    recommendations: list[MobileRecommendation]
    model_version: str | None = None


# ---------------------------------------------------------------------------
# Почему принятое предложение сейчас не сработает:
#   no_consent       — клиент отозвал согласие на персональные предложения;
#   campaign_stopped — банк остановил кампанию;
#   budget_spent     — у кампании кончился бюджет;
#   monthly_cap      — клиент уже получил всё, что кампания даёт за месяц;
#   daily_limit      — кампания исчерпала сегодняшний лимит, завтра заработает снова;
#   not_suitable     — клиент перестал подходить под условия кампании.
OfferProblem = Literal[
    "no_consent", "campaign_stopped", "budget_spent", "monthly_cap", "daily_limit", "not_suitable"
]


class CustomerOffer(CashbackCaps):
    """Предложение, которое клиенту уже показали, со всеми условиями."""

    recommendation_id: uuid.UUID
    mcc_code: str
    category_name: str
    category_icon_url: str
    cashback_rate: str = Field(examples=["5%"])
    # За покупку дешевле кэшбэка не будет; null — подойдёт любая.
    min_purchase_amount: Decimal | None = None
    terms_summary: str = Field(max_length=140)
    campaign_id: uuid.UUID
    campaign_name: str
    expires_at: datetime
    # Когда клиент его принял; null — ещё не ответил.
    accepted_at: datetime | None = None
    problem: OfferProblem | None = Field(
        default=None,
        description="Почему за покупку сейчас не заплатят; null — предложение действует. "
        "Бывает только у принятых: остальные такие не показываются.",
    )


class CustomerOffersResponse(BaseModel):
    user_id: uuid.UUID
    # Приняты: ждут покупку в своей категории, каждое — одну. С ``problem`` — не
    # сработают, пока причина не исчезнет.
    accepted: list[CustomerOffer]
    # Ждут ответа: принять, отложить или отказаться.
    open: list[CustomerOffer]


# ---------------------------------------------------------------------------
class CashbackCategory(BaseModel):
    mcc_code: str
    category_name: str
    category_icon_url: str
    # Клиент отказался от категории: предложений по ней не будет.
    excluded: bool


class CashbackCategoriesResponse(BaseModel):
    user_id: uuid.UUID
    categories: list[CashbackCategory]


# ---------------------------------------------------------------------------
class RespondAction(str, Enum):
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    SNOOZE = "SNOOZE"


class RespondRequest(BaseModel):
    action: RespondAction
    # Канал, в котором клиент увидел предложение (фаза 16, миграция 003).
    # Мобильное приложение по умолчанию — IN_APP.
    channel: Literal["PUSH", "SMS", "EMAIL", "IN_APP"] = "IN_APP"


class RespondResponse(BaseModel):
    recommendation_id: uuid.UUID
    action: RespondAction
    accepted_offer_key: str | None = None
    snooze_until: datetime | None = None


# ---------------------------------------------------------------------------
class CashbackHistoryItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    accrual_id: uuid.UUID
    transaction_id: str
    mcc_code: str
    category_name: str
    transaction_amount: Decimal
    cashback_amount: Decimal
    status: str
    accrued_at: datetime
    payout_date: date | None = Field(
        description="Когда выплачен (PAID) или будет выплачен (PENDING) кэшбэк. "
        "PENDING с наступившей датой — деньги уже переводят."
    )
    refunded_amount: Decimal = Field(
        description="Сколько от покупки вернули: cashback_amount уже уменьшен. "
        "Вернули всё — status CANCELLED."
    )


# К причинам принятого предложения добавляются свои у покупки:
#   amount_too_small — дешевле ``min_purchase_amount``;
#   offer_expired    — предложение к этому времени закончилось;
#   accepted_later   — предложение приняли уже после покупки;
#   refunded         — покупку вернули;
#   no_cashback      — по условиям кампании за неё ничего не положено;
#   other            — предложение не подошло, подробности — у поддержки банка.
RefusalReason = (
    OfferProblem
    | Literal[
        "amount_too_small", "offer_expired", "accepted_later", "refunded", "no_cashback", "other"
    ]
)


class CashbackRefusal(BaseModel):
    """Покупка, на которую было предложение, но кэшбэк не начислен."""

    transaction_id: str
    mcc_code: str
    category_name: str
    transaction_amount: Decimal
    purchased_at: datetime
    campaign_name: str | None
    reason: RefusalReason
    min_purchase_amount: Decimal | None = Field(
        description="От какой суммы кэшбэк был бы; только у amount_too_small."
    )


class CashbackHistoryResponse(BaseModel):
    user_id: uuid.UUID
    period_from: datetime
    period_to: datetime
    items: list[CashbackHistoryItem]
    refusals: list[CashbackRefusal]


class OfferNotification(CashbackCaps):
    """Входящее in-app уведомление об оффере (B52): то, что доставил
    transaction_listener, и только по офферам, на которые ещё можно ответить."""

    type: Literal["offer"] = "offer"
    recommendation_id: uuid.UUID
    mcc_code: str
    category_name: str
    category_icon_url: str
    cashback_rate: str
    campaign_id: uuid.UUID | None = None
    campaign_name: str | None = None
    expires_at: datetime
    delivered_at: datetime | None = None
    deeplink: str


class PayoutNotification(BaseModel):
    """Кэшбэк выплачен: одно сообщение на месяц выплаты, общей суммой.

    Опоздавшие покупки, выплаченные позже в том же месяце, увеличивают сумму и
    сдвигают ``delivered_at``; само сообщение (``payout_month``) — прежнее."""

    type: Literal["cashback_paid"] = "cashback_paid"
    payout_month: str = Field(description="Month of the payout, YYYY-MM.")
    amount: Decimal
    currency: str = "RUB"
    purchases: int
    delivered_at: datetime


class RefundNotification(BaseModel):
    """Покупку вернули, и кэшбэк за неё уменьшен: одно сообщение на покупку.

    Ещё один частичный возврат меняет суммы и сдвигает ``delivered_at``; само
    сообщение (``transaction_id``) — прежнее."""

    type: Literal["cashback_refund"] = "cashback_refund"
    transaction_id: str
    mcc_code: str
    category_name: str
    transaction_amount: Decimal
    refunded_amount: Decimal = Field(description="Сколько от покупки вернули.")
    cancelled_cashback: Decimal = Field(description="Сколько кэшбэка из-за этого отменено.")
    cashback_amount: Decimal = Field(description="Сколько кэшбэка за покупку осталось.")
    to_withhold: Decimal = Field(
        description="Лишнее из уже выплаченного за покупку: удерживают из следующих выплат. "
        "Сколько осталось удержать всего — refund_debt баланса."
    )
    currency: str = "RUB"
    delivered_at: datetime


MobileNotification = Annotated[
    OfferNotification | PayoutNotification | RefundNotification, Field(discriminator="type")
]


class MobileNotificationsResponse(BaseModel):
    user_id: uuid.UUID
    notifications: list[MobileNotification]


class UpcomingPayout(BaseModel):
    payout_date: date = Field(description="Не позже сегодня — деньги уже переводят.")
    amount: Decimal


class CashbackBalance(BaseModel):
    user_id: uuid.UUID
    pending_amount: Decimal
    refund_debt: Decimal = Field(
        description="Кэшбэк за покупки, возвращённые после его выплаты: удержат из следующих."
    )
    upcoming_payouts: list[UpcomingPayout] = Field(
        description="Когда и сколько придёт, ближайшая первой. "
        "Вместе — pending_amount за вычетом refund_debt."
    )
    available_amount: Decimal
    paid_amount: Decimal
    currency: str = "RUB"
