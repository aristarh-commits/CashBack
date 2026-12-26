"""Pydantic v2 request/response schemas for the Campaign Manager."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Optional

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.reference_data import NOT_OFFERED_MCC

_MCC_RE = re.compile(r"^\d{4}$")
_ALLOWED_CHANNELS = {"ONLINE", "POS", "ATM", "MOBILE"}


# ---------------------------------------------------------------------------
# Campaigns
# ---------------------------------------------------------------------------
def _utc(dt: datetime) -> datetime:
    """Дата без пояса — UTC: колонки TIMESTAMPTZ, а сравнение naive с aware
    падало TypeError → 500 (B37)."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_utc)]

# Границы колонок NUMERIC(15,2) и NUMERIC(5,2): лишний разряд был 500 от
# Postgres, а не 422 (B37).
Money = Annotated[Decimal, Field(max_digits=15, decimal_places=2)]
Rate = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]
SegmentId = Annotated[int, Field(ge=0, le=2_147_483_647)]


class RateTier(BaseModel):
    """Ступень шкалы: ставка ``rate`` на часть суммы ``(min_amount,
    max_amount]``; ``max_amount`` null — без верхней границы. Нечисловая
    ставка ломала бы ``calculate_cashback`` на каждой покупке по кампании."""

    min_amount: Money = Field(default=Decimal("0"), ge=0)
    max_amount: Money | None = None
    rate: Rate

    @model_validator(mode="after")
    def _bounds(self):
        if self.max_amount is not None and self.max_amount <= self.min_amount:
            raise ValueError("max_amount must be greater than min_amount")
        return self


class CampaignCreate(BaseModel):
    """Поля кампании и все их правила. ``PATCH`` проверяет этой же схемой
    итоговое состояние черновика (``merged_draft``), своих правил у него нет."""

    name: str = Field(min_length=1, max_length=255)
    target_segment_ids: list[SegmentId] = Field(min_length=1)
    cashback_rate: Rate
    min_transaction_amount: Money | None = Field(default=None, ge=0)
    budget_total: Money = Field(gt=0)
    start_date: UtcDatetime
    end_date: UtcDatetime
    allowed_channels: list[str] = Field(default_factory=list)
    require_existing_behavior: bool = False
    rate_tiers: list[RateTier] | None = None
    # Поля визарда (фаза 22). daily_limit — не платить за покупки этого дня
    # (по Москве), как только начисления кампании за них его достигли (этап C,
    # B22): статус не меняется, поэтому и авто-возобновления не нужно.
    daily_limit: Money | None = Field(default=None, gt=0)
    # Потолок кэшбэка (миграция 029); null — без предела. Покупка сверх него
    # оплачивается до предела, а не отклоняется.
    max_cashback_per_purchase: Money | None = Field(default=None, gt=0)
    max_cashback_per_month: Money | None = Field(
        default=None,
        gt=0,
        description="Per customer, for purchases of one calendar month (Moscow time).",
    )
    auto_pause: bool = Field(
        default=True,
        description=(
            "Kept for compatibility, no longer changes behaviour: once the "
            "accruals for a day's purchases (Moscow time) reach daily_limit, "
            "the campaign pays for no more of them (status unchanged)."
        ),
    )
    rfm_min: int | None = Field(default=None, ge=1, le=5)
    rfm_max: int | None = Field(default=None, ge=1, le=5)
    # Контрольная группа: какой доле подходящих клиентов кампанию не предлагать,
    # чтобы измерить её эффект. 0 — не измерять. После запуска не меняется.
    control_share: Decimal = Field(
        default=Decimal("0.10"), ge=0, le=Decimal("0.5"), decimal_places=2
    )
    mcc_codes: list[str] = Field(min_length=1)
    # Per-категорийная мин. сумма транзакции {mcc_code: amount} (фаза 22).
    # Отсутствующие категории берут общий ``min_transaction_amount``.
    min_tx_amounts: dict[str, Annotated[Money, Field(ge=0)]] | None = None

    @field_validator("allowed_channels")
    @classmethod
    def _channels_are_known(cls, v: list[str]) -> list[str]:
        for ch in v:
            if ch not in _ALLOWED_CHANNELS:
                raise ValueError(
                    f"unknown channel: {ch!r} " f"(allowed: {sorted(_ALLOWED_CHANNELS)})"
                )
        return v

    @field_validator("mcc_codes")
    @classmethod
    def _mcc_codes_valid(cls, v: list[str]) -> list[str]:
        for code in v:
            if not _MCC_RE.match(code):
                raise ValueError(f"mcc_code {code!r} must be 4 digits")
            if code in NOT_OFFERED_MCC:
                raise ValueError(f"cashback is not offered for mcc_code {code!r}")
        return list(dict.fromkeys(v))  # повтор кода — нарушение PK

    @field_validator("rate_tiers")
    @classmethod
    def _tiers_do_not_overlap(cls, v: list[RateTier] | None) -> list[RateTier] | None:
        ordered = sorted(v or [], key=lambda t: t.min_amount)
        for lower, upper in zip(ordered, ordered[1:]):
            if lower.max_amount is None or lower.max_amount > upper.min_amount:
                raise ValueError("rate_tiers must not overlap")
        return v

    @model_validator(mode="after")
    def _dates_consistent(self):
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be strictly after start_date")
        return self

    @model_validator(mode="after")
    def _wizard_fields_consistent(self):
        if self.rfm_min is not None and self.rfm_max is not None and self.rfm_min > self.rfm_max:
            raise ValueError("rfm_min must be ≤ rfm_max")
        if self.daily_limit is not None and self.daily_limit > self.budget_total:
            raise ValueError("daily_limit must not exceed budget_total")
        if (
            self.max_cashback_per_purchase is not None
            and self.max_cashback_per_month is not None
            and self.max_cashback_per_purchase > self.max_cashback_per_month
        ):
            raise ValueError("max_cashback_per_purchase must not exceed max_cashback_per_month")
        unknown = sorted(set(self.min_tx_amounts or {}) - set(self.mcc_codes))
        if unknown:
            raise ValueError(f"min_tx_amounts for categories not in mcc_codes: {unknown}")
        return self


class CampaignUpdate(BaseModel):
    """Partial update for ``PATCH /campaigns/{id}`` — DRAFT campaigns only.

    Only the types are checked here; the rules (and nulls in fields that
    cannot be empty) are checked by ``CampaignCreate`` on the merged state.
    """

    name: str | None = None
    target_segment_ids: list[int] | None = None
    cashback_rate: Decimal | None = None
    min_transaction_amount: Decimal | None = None
    budget_total: Decimal | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    allowed_channels: list[str] | None = None
    require_existing_behavior: bool | None = None
    rate_tiers: list[RateTier] | None = None
    mcc_codes: list[str] | None = None
    # Поля визарда (фаза 22).
    daily_limit: Decimal | None = None
    max_cashback_per_purchase: Decimal | None = None
    max_cashback_per_month: Decimal | None = None
    auto_pause: bool | None = None
    rfm_min: int | None = None
    rfm_max: int | None = None
    control_share: Decimal | None = None
    # Заменяет минимумы всех категорий; без него сохраняются прежние.
    min_tx_amounts: dict[str, Decimal] | None = None


class CampaignLaunch(BaseModel):
    """Кто готовил запуск и кто его подтвердил (миграция 032).

    У запущенных до неё всё, кроме автора, пусто. ``return_reason`` — почему
    черновик вернули; отправка его убирает."""

    author: str | None = None
    submitted_by: uuid.UUID | None = None
    submitted_by_name: str | None = None
    submitted_at: datetime | None = None
    approved_by_name: str | None = None
    approved_at: datetime | None = None
    return_reason: str | None = None


class CampaignChange(BaseModel):
    """Пополнение бюджета или продление срока запущенной кампании.

    ``budget_to`` и ``end_to`` null — не меняется. ``reason`` — почему отклонили."""

    change_id: uuid.UUID
    status: Literal["PENDING", "APPROVED", "REJECTED", "WITHDRAWN"]
    budget_from: Decimal
    budget_to: Decimal | None = None
    end_from: datetime
    end_to: datetime | None = None
    requested_by: uuid.UUID | None = None
    requested_by_name: str | None = None
    requested_at: datetime
    decided_by_name: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None


class CampaignResponse(BaseModel):
    """Без правил ``CampaignCreate``: строка, которая им не отвечает (старые
    данные, ручная правка БД), роняла в 500 весь ``GET /campaigns`` (B37)."""

    model_config = ConfigDict(from_attributes=True)

    campaign_id: uuid.UUID
    name: str
    status: str
    target_segment_ids: list[int]
    cashback_rate: Decimal
    min_transaction_amount: Decimal | None = None
    budget_total: Decimal
    budget_spent: Decimal
    offers_stopped: bool = Field(
        default=False,
        description="Остались последние 10 % бюджета: новых предложений нет, кампания "
        "платит только по уже принятым.",
    )
    start_date: datetime
    end_date: datetime
    allowed_channels: list[str] = Field(default_factory=list)
    require_existing_behavior: bool = False
    rate_tiers: list[dict] | None = None
    daily_limit: Decimal | None = None
    max_cashback_per_purchase: Decimal | None = None
    max_cashback_per_month: Decimal | None = None
    auto_pause: bool = True
    rfm_min: int | None = None
    rfm_max: int | None = None
    control_share: Decimal = Decimal("0")
    mcc_codes: list[str] = Field(default_factory=list)
    created_by: uuid.UUID | None = None
    # Per-категорийная мин. сумма {mcc_code: amount} (фаза 22).
    min_tx_amounts: dict[str, Decimal] = Field(default_factory=dict)
    # Этап C (B24): когда кампанию отправили в архив; null — не в архиве.
    archived_at: datetime | None = None
    launch: CampaignLaunch = Field(default_factory=CampaignLaunch)
    # Пополнения и продления после запуска, последнее — первым.
    changes: list[CampaignChange] = Field(default_factory=list)


class CampaignLaunchVersion(BaseModel):
    """``submitted_at`` кампании, которую видел сотрудник: подтвердить или
    вернуть можно только эту отправку, а не ту, что её тем временем сменила."""

    submitted_at: AwareDatetime


def _no_nul(value: str) -> str:
    """Postgres не хранит NUL в тексте: без проверки это 500, а не 422."""
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")
    return value


Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
    AfterValidator(_no_nul),
]


class CampaignReturn(CampaignLaunchVersion):
    reason: Reason


class CampaignChangeRequest(BaseModel):
    """Больше бюджета, позже конец или то и другое. Остальные условия запущенной
    кампании не меняются: лишнее поле — 422, а не молчаливый пропуск."""

    model_config = ConfigDict(extra="forbid")

    budget_total: Money | None = Field(default=None, gt=0)
    end_date: UtcDatetime | None = None

    @model_validator(mode="after")
    def _changes_something(self):
        if self.budget_total is None and self.end_date is None:
            raise ValueError("budget_total or end_date is required")
        return self


class CampaignChangeRejection(BaseModel):
    reason: Reason


class CampaignSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    campaign_id: uuid.UUID
    name: str
    status: str
    budget_total: Decimal
    budget_spent: Decimal
    cashback_rate: Decimal
    start_date: datetime
    end_date: datetime
    mcc_codes: list[str] = Field(default_factory=list)
    archived_at: datetime | None = None


class StatusActionResponse(BaseModel):
    campaign_id: uuid.UUID
    previous: str
    current: str
    action: str
    # Этап C (B25): кампания активна, но платить начнёт только со start_date.
    starts_in_future: bool = False


class CampaignBudget(BaseModel):
    """``GET /campaigns/{id}/budget`` — только чтение (этап C, B23).

    ``spent_today`` — начисления за покупки с полуночи по Москве; ``remaining_today``
    — сколько ещё можно начислить сегодня (null без ``daily_limit``).
    """

    campaign_id: uuid.UUID
    budget_total: Decimal
    budget_spent: Decimal
    remaining: Decimal
    daily_limit: Decimal | None = None
    spent_today: Decimal
    remaining_today: Decimal | None = None


class ApplicableCampaign(BaseModel):
    """Кампания, которую клиенту можно предложить (``offerable_campaigns``), и MCC, по
    которым она ему положена."""

    campaign_id: uuid.UUID
    name: str
    cashback_rate: Decimal
    remaining_budget: Decimal
    mcc_codes: list[str]


class CampaignEffect(BaseModel):
    """Что добавил кэшбэк: траты клиентов с предложениями против контрольной группы.

    ``state``: ``no_control`` — группы нет, сравнивать не с кем; ``collecting`` —
    ещё не считали или покупателей мало; ``unclear`` — разница в пределах
    погрешности; ``positive`` / ``negative`` — покупок стало больше / меньше."""

    state: Literal["no_control", "collecting", "unclear", "positive", "negative"]
    control_share: Decimal = Decimal("0")
    computed_at: datetime | None = None
    since: datetime | None = None
    until: datetime | None = None
    offered_clients: int = 0
    offered_buyers: int = 0
    offered_avg: Decimal | None = None  # траты на клиента группы за период
    control_clients: int = 0
    control_buyers: int = 0
    control_avg: Decimal | None = None
    # Покупки, которых без кэшбэка не было бы: оценка и границы 95 %.
    extra_amount: Decimal | None = None
    extra_low: Decimal | None = None
    extra_high: Decimal | None = None
    cashback: Decimal | None = None
    # Только у доказанного прироста: сколько новых покупок на 1 ₽ кэшбэка и
    # сколько банк должен зарабатывать с покупки (%), чтобы кэшбэк окупился.
    extra_per_ruble: float | None = None
    break_even_pct: float | None = None


class CampaignStats(BaseModel):
    campaign_id: uuid.UUID
    impressions: int = 0  # показы
    reach: int = 0  # клиенты, которым предложение показали хотя бы раз
    clicks: int = 0
    accepted: int = 0
    transactions: int = 0
    revenue: Decimal = Decimal("0")
    cashback_paid: Decimal = Decimal("0")
    ctr: float = 0.0
    conversion_rate: float = 0.0
    effect: CampaignEffect


class AudienceEstimateResponse(BaseModel):
    """Охват кампании: ``estimated_users`` — кто сможет получить предложение,
    остальное — почему не все клиенты сегментов (каждый учтён один раз)."""

    estimated_users: int
    in_segments: int
    without_consent: int
    outside_rfm: int
    opted_out: int
    in_control: int = 0  # доля подходящих: у новой кампании группы ещё нет


# ---------------------------------------------------------------------------
# Reference dictionaries (фаза 21)
# ---------------------------------------------------------------------------
class SegmentRef(BaseModel):
    """Сегментная корзина для UI: id, витринное имя, живой размер аудитории и
    децильная раскладка (чтобы фронт и rec_api читали маппинг из одного ответа)."""

    id: str
    name: str
    count: int
    deciles: list[int]


class MccCategoryRef(BaseModel):
    code: str
    name: str
    icon: str  # имя Lucide-иконки (не emoji) — см. reference_data.py


# ---------------------------------------------------------------------------
# ML explanations (фаза 25) — список клиентов для левой панели.
# ---------------------------------------------------------------------------
class MlCustomer(BaseModel):
    customer_id: str
    name: str
    segment: str  # витринное имя корзины (или «—»)
    prediction: float  # последняя model_score из recommendations


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------
class FunnelStep(BaseModel):
    name: str
    count: int
    drop_off_pct: float = 0.0
    # Фаза 24: стадия «ждёт данных» (доставлено, но нет откликов) — фронт
    # рисует пунктир/баннер вместо нулей.
    pending: bool = False


class FunnelResponse(BaseModel):
    campaign_id: uuid.UUID | None = None
    period_days: int
    steps: list[FunnelStep]


class SegmentMatrixCell(BaseModel):
    segment_id: int
    mcc_code: str
    impressions: int
    accepted: int
    ctr: float
    # Принятые предложения ячейки, по которым прошла покупка с кэшбэком
    # (начисление с recommendation_id) — база «Конверсии» в UI (B50).
    converted: int = 0


class CohortRetentionCell(BaseModel):
    cohort_month: str
    period: int
    active_users: int
    retention: float


class TopCampaignItem(BaseModel):
    campaign_id: uuid.UUID
    name: str
    metric: float


# ---------------------------------------------------------------------------
# A/B testing
# ---------------------------------------------------------------------------
# Что вариант делает с выдачей — исполняет recommendation_api
# (app/experiments.py, RANKING_STRATEGIES): другое имя ничего бы не изменило.
ABStrategy = Literal["LightGBMRanker", "SVDRanker", "PopularityRanker", "CashbackRateRanker"]


class ABStrategyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Сколько предложений показывать; не задано — сколько обычно.
    top_k: int | None = Field(default=None, ge=1, le=20)


class ABVariantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    traffic_weight: float = Field(ge=0.0, le=1.0)
    strategy_class: ABStrategy
    strategy_params: ABStrategyParams | None = None
    # Контроль эксперимента (B34); не указан ни у одного — первый вариант.
    is_control: bool = False


class ABExperimentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    # Другой метрики эксперимент не измеряет: доля принявших предложение.
    target_metric: Literal["acceptance_rate"] = "acceptance_rate"
    start_date: UtcDatetime
    end_date: UtcDatetime | None = None
    variants: list[ABVariantCreate] = Field(min_length=2, max_length=10)

    @model_validator(mode="after")
    def _dates_consistent(self):
        if self.end_date is not None and self.end_date <= self.start_date:
            raise ValueError("end_date must be strictly after start_date")
        return self

    @model_validator(mode="after")
    def _weights_sum_to_one(self):
        total = sum(v.traffic_weight for v in self.variants)
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"traffic_weight values must sum to 1.0 (got {total:g})")
        names = [v.name for v in self.variants]
        if len(set(names)) != len(names):
            raise ValueError("variant names must be unique within an experiment")
        controls = [v for v in self.variants if v.is_control]
        if len(controls) > 1:
            raise ValueError("at most one variant can be the control")
        if not controls:
            self.variants[0].is_control = True
        return self


class ABVariantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    variant_id: uuid.UUID
    name: str
    traffic_weight: float
    strategy_class: str
    strategy_params: dict[str, Any] | None = None
    is_control: bool = False


class ABExperimentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    experiment_id: uuid.UUID
    name: str
    status: str
    target_metric: str
    start_date: datetime
    end_date: datetime | None
    variants: list[ABVariantResponse] = Field(default_factory=list)


class ABVariantStats(BaseModel):
    variant_id: uuid.UUID
    name: str
    n: int = 0  # клиентов, которым показали хотя бы одно предложение
    successes: int = 0  # из них приняли хотя бы одно
    rate: float = 0.0
    # Во сколько обошёлся вариант: кэшбэк, начисленный по предложениям, которые
    # он показал, за вычетом возвратов, и число таких покупок. null — показы не
    # связаны с предложениями (записаны до миграции 022), расход неизвестен.
    cashback: Decimal | None = Decimal("0")
    purchases: int = 0


class ABResults(BaseModel):
    experiment_id: uuid.UUID
    target_metric: str
    control: ABVariantStats
    treatment: ABVariantStats
    diff: float
    z: float | None = None
    p_value: float | None = None
    confidence_interval: tuple[float, float] | None = None
    significance: str  # significant | trending | no_data
    # Направление (B34): при significant — какой вариант лучше по целевой
    # метрике (treatment | control); иначе null. «Значимо» ≠ «тест лучше».
    winner: str | None = None


class ABAssignmentResponse(BaseModel):
    user_id: uuid.UUID
    experiment_id: uuid.UUID
    variant_id: uuid.UUID
    variant_name: str
    assigned_at: datetime


# ---------------------------------------------------------------------------
# Auth / admin users (фаза 15)
# ---------------------------------------------------------------------------
_ADMIN_ROLES = {"ADMIN", "MARKETER", "ANALYST", "SUPPORT"}
_BCRYPT_MAX_BYTES = 72


def _fits_bcrypt(v: str) -> str:
    # bcrypt ≥ 5 бросает ValueError на пароле длиннее 72 байт → было 500.
    if len(v.encode()) > _BCRYPT_MAX_BYTES:
        raise ValueError(f"password must be at most {_BCRYPT_MAX_BYTES} bytes")
    return v


_BcryptPassword = Annotated[str, AfterValidator(_fits_bcrypt)]


def _six_digits(v: Any) -> Any:
    # Приложения показывают код как «123 456».
    return "".join(v.split()) if isinstance(v, str) else v


LoginCode = Annotated[str, BeforeValidator(_six_digits), StringConstraints(pattern=r"^[0-9]{6}$")]


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)
    # Без кода — 401 «one-time code required», если он у сотрудника настроен.
    code: LoginCode | None = None


class TokenPairResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    # true → access-токен годится только для /auth/me и /auth/change-password.
    must_change_password: bool = False
    # true → только они же и /auth/code/*: сначала настроить одноразовый код.
    must_set_login_code: bool = False


class LoginCodeSetup(BaseModel):
    """Ключ для приложения-аутентификатора: QR-кодом (``uri``) или вручную."""

    secret: str
    uri: str


class LoginCodeConfirm(BaseModel):
    code: LoginCode


class RefreshRequest(BaseModel):
    refresh_token: str


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: _BcryptPassword = Field(min_length=12, max_length=128)


class AdminUserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: uuid.UUID
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None = None
    must_change_password: bool = False
    login_code_set: bool = False
    # Только в /auth/me: код обязателен, но ещё не настроен.
    must_set_login_code: bool = False
    # Фаза 26: права роли из role_permissions (для /auth/me — фронт-гейты).
    permissions: dict[str, bool] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Role permissions matrix (фаза 26)
# ---------------------------------------------------------------------------
class RolePermissionsUpdate(BaseModel):
    permissions: dict[str, bool] = Field(min_length=1)


class AdminUserCreate(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    # Остальное — security.password_policy_violation, как при смене пароля.
    password: _BcryptPassword = Field(min_length=12, max_length=128)
    full_name: str = Field(min_length=1, max_length=255)
    role: str = "ANALYST"

    @field_validator("role")
    @classmethod
    def _role_known(cls, v: str) -> str:
        if v not in _ADMIN_ROLES:
            raise ValueError(f"unknown role: {v!r} (allowed: {sorted(_ADMIN_ROLES)})")
        return v


class AdminUserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    role: str | None = None
    is_active: bool | None = None
    password: _BcryptPassword | None = Field(default=None, min_length=12, max_length=128)

    @field_validator("full_name", "role", "is_active", "password", mode="before")
    @classmethod
    def _not_null(cls, v: Any) -> Any:
        # Валидатор вызывается только для присланных полей: «не менять» — это
        # не прислать поле, а null нарушал NOT NULL → 500 (B37).
        if v is None:
            raise ValueError("must not be null")
        return v

    @field_validator("role")
    @classmethod
    def _role_known(cls, v: str | None) -> str | None:
        if v is not None and v not in _ADMIN_ROLES:
            raise ValueError(f"unknown role: {v!r} (allowed: {sorted(_ADMIN_ROLES)})")
        return v


# ---------------------------------------------------------------------------
# Analytics: daily trend + channels (фаза 16)
# ---------------------------------------------------------------------------
class DailyTrendPoint(BaseModel):
    date: str  # YYYY-MM-DD
    segment_bucket: str  # premium|mass|young|senior|business
    accepted: int


class DailyTrendResponse(BaseModel):
    campaign_id: uuid.UUID | None = None
    period_days: int
    points: list[DailyTrendPoint]


class ChannelStats(BaseModel):
    channel: str  # PUSH|SMS|EMAIL|IN_APP
    sent: int
    opened: int  # response_status != PENDING
    converted: int  # response_status == ACCEPTED
    pending: bool = False  # отправлено, но откликов ещё нет (фаза 24)


# ---------------------------------------------------------------------------
# Aggregated KPIs (фаза 24) — единый эндпоинт для дашборда и аналитики,
# чтобы цифры сходились (не считаются на клиенте).
# ---------------------------------------------------------------------------
class KpiTrends(BaseModel):
    """% к предыдущему периоду той же длины; null — база слишком мала для
    сравнения (меньше ``MIN_TREND_BASE`` наблюдений в одном из периодов, B11)."""

    reach: float | None = None
    spent: float | None = None
    ctr: float | None = None


class KpiResponse(BaseModel):
    campaigns_count: int
    reach: int
    spent: Decimal
    budget: Decimal
    avg_ctr: float  # доля 0..1
    trends: KpiTrends
    # Начислено кэшбэка за период с учётом кампании и сегмента (B50: карточка
    # «Начислено кэшбэка» брала budget_spent кампании за всё время).
    accrued: Decimal = Decimal("0")
    # «Нет данных», пока spent==0 и avg_ctr==0 (контракт фазы 24).
    has_data: bool = True


# ---------------------------------------------------------------------------
# ML limits (фаза 18) — бизнес-ограничения ML-рекомендаций
# ---------------------------------------------------------------------------
_SEGMENT_BUCKETS = {"premium", "mass", "young", "senior", "business"}
_RISK_LEVELS = {"low", "medium", "high"}


class MlLimitItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    segment_bucket: str
    min_rate: Rate
    max_rate: Rate
    daily_budget: Money = Field(ge=0)
    auto_approve: bool = False
    risk_level: str = "medium"

    @field_validator("segment_bucket")
    @classmethod
    def _bucket_known(cls, v: str) -> str:
        if v not in _SEGMENT_BUCKETS:
            raise ValueError(f"unknown segment bucket: {v!r} (allowed: {sorted(_SEGMENT_BUCKETS)})")
        return v

    @field_validator("risk_level")
    @classmethod
    def _risk_known(cls, v: str) -> str:
        if v not in _RISK_LEVELS:
            raise ValueError(f"unknown risk level: {v!r} (allowed: {sorted(_RISK_LEVELS)})")
        return v

    @model_validator(mode="after")
    def _rates_consistent(self):
        if self.min_rate > self.max_rate:
            raise ValueError("min_rate must not exceed max_rate")
        return self


class MlLimitsResponse(BaseModel):
    global_enabled: bool
    limits: list[MlLimitItem]
    updated_by: str | None = None
    updated_at: datetime | None = None


class MlLimitsUpdate(BaseModel):
    global_enabled: bool | None = None
    limits: list[MlLimitItem] | None = Field(default=None, min_length=1)


# ---------------------------------------------------------------------------
# Операции
# ---------------------------------------------------------------------------
OperationObject = Literal["unpaid", "dead_letter", "quarantine"]
OperationAction = Literal["retry", "close", "reopen"]


class NightlyJob(BaseModel):
    """``overdue`` — тот же порог, что у алертов EtlStageOverdue и
    ModelTrainingOverdue."""

    job: str  # этап ETL или "ml_training"
    succeeded_at: datetime
    overdue: bool
    # Только у обучения: новую модель забраковала проверка качества и почему.
    rejected: bool = False
    outcome: str | None = None


class UnpaidFinding(BaseModel):
    transaction_id: str
    user_id: uuid.UUID
    campaign_id: uuid.UUID
    campaign_name: str
    campaign_status: str
    mcc_code: str
    amount: Decimal
    cashback: Decimal
    transaction_at: datetime
    found_at: datetime
    pending: OperationAction | None = None


class UnpaidFindings(BaseModel):
    total: int
    cashback: Decimal
    items: list[UnpaidFinding]


class DeadLetter(BaseModel):
    letter_id: str
    message_at: datetime
    source: str
    error: str
    # Поля покупки или возврата; null — содержимое не прочитать.
    event: dict[str, str | None] | None = None
    pending: OperationAction | None = None


class DeadLetters(BaseModel):
    total: int
    items: list[DeadLetter]


class QuarantineReason(BaseModel):
    text: str
    count: int


class QuarantineFile(BaseModel):
    file: str
    kind: str
    entries: int
    reasons: list[QuarantineReason]
    pending: OperationAction | None = None


class Quarantine(BaseModel):
    total: int
    entries: int
    items: list[QuarantineFile]


class RefundDebt(BaseModel):
    """Клиенту выплатили кэшбэк, а потом он вернул покупку."""

    user_id: uuid.UUID
    external_id: str
    owed: Decimal
    # Сколько из долга удержат выплаты уже начисленного кэшбэка; остальное
    # ждёт новых покупок клиента.
    covered: Decimal
    last_refund_at: datetime | None = None


class RefundDebts(BaseModel):
    total: int
    owed: Decimal
    covered: Decimal
    items: list[RefundDebt]


class OperationRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: uuid.UUID
    object: OperationObject
    action: OperationAction
    target: str
    reason: str | None = None
    requested_by_email: str
    requested_at: datetime
    status: Literal["PENDING", "DONE", "FAILED"]
    result: str | None = None
    finished_at: datetime | None = None
    # Закрытие, которое ещё можно отменить (``reopen``).
    can_reopen: bool = False
    # Ждёт дольше порога алерта OperationRequestStuck: исполнитель стоит.
    stuck: bool = False


class OperationsOverview(BaseModel):
    """``total`` — сколько всего; ``items`` — первые, самые старые (у долгов —
    те, которые больше всего не с чего удержать)."""

    jobs: list[NightlyJob]
    unpaid: UnpaidFindings
    dead_letters: DeadLetters
    quarantine: Quarantine
    refund_debts: RefundDebts
    requests: list[OperationRequest]


class OperationRequestCreate(BaseModel):
    object: OperationObject
    action: OperationAction
    targets: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        min_length=1, max_length=100
    )
    reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _closed_with_reason(self):
        self.reason = (self.reason or "").strip() or None
        if (self.action == "close") != (self.reason is not None):
            raise ValueError("reason is required to close and only to close")
        if any("\x00" in value for value in (*self.targets, self.reason or "")):
            raise ValueError("NUL characters are not allowed")
        return self


class SkippedOperation(BaseModel):
    target: str
    # not_open — уже разобрано; not_closed — закрытие уже не отменить;
    # busy — по этой цели ждёт другое действие.
    why: Literal["not_open", "not_closed", "busy"]


class OperationRequestsCreated(BaseModel):
    requests: list[OperationRequest]
    skipped: list[SkippedOperation]


# ---------------------------------------------------------------------------
# Реестры выплат (/payouts)
# ---------------------------------------------------------------------------
class PayoutDue(BaseModel):
    customers: int  # кому переводить; кому после удержания нечего, не считается
    purchases: int
    amount: Decimal  # к переводу
    held: Decimal  # удержано за покупки, возвращённые после выплаты


class NextPayout(BaseModel):
    payout_date: date
    amount: Decimal  # начислено за покупки этого месяца


class PayoutRegister(PayoutDue):
    register_id: int
    status: Literal["OPEN", "CONFIRMED", "CANCELLED"]
    payout_date: date  # 1-е число: в реестре покупки до него
    refused_customers: int  # банк не зачислил, войдут в следующий реестр
    refused_amount: Decimal
    created_by_name: str | None = None
    created_at: datetime
    closed_by_name: str | None = None
    closed_at: datetime | None = None


class PayoutsOverview(BaseModel):
    due: PayoutDue | None  # null — открыт реестр: новый — после его закрытия
    next: NextPayout
    registers: list[PayoutRegister]  # последние, новые первыми


# Номер клиента — как в файле (users.external_id).
CustomerNumber = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64),
    AfterValidator(_no_nul),
]


class PayoutConfirmation(BaseModel):
    """Деньги зачислены всем из файла, кроме перечисленных."""

    model_config = ConfigDict(extra="forbid")

    refused: list[CustomerNumber] = Field(default_factory=list, max_length=100_000)


# ---------------------------------------------------------------------------
# Карточка клиента (GET /customers/card)
# ---------------------------------------------------------------------------
class CustomerMoney(BaseModel):
    pending: Decimal  # начислено, ждёт выплаты
    paid: Decimal  # выплачено за всё время
    refund_debt: Decimal  # удержат из следующих выплат после возвратов


class CustomerAccrual(BaseModel):
    transaction_id: str
    campaign_name: str
    mcc_code: str
    amount: Decimal
    cashback: Decimal  # после возвратов
    # CANCELLED — покупку вернули целиком.
    status: Literal["PENDING", "PAID", "CANCELLED"]
    purchased_at: datetime
    # Когда выплатят (PENDING; не позже сегодня — срок наступил) или выплатили (PAID).
    payout_date: date | None = None
    payout_register: int | None = None  # последний реестр, в который вошёл кэшбэк
    payout_refused: bool = False  # банк его не зачислил, войдёт в следующий
    paid_amount: Decimal | None = None  # выплачено больше положенного: был возврат
    refunded_amount: Decimal
    refunded_cashback: Decimal
    last_refund_at: datetime | None = None


class CustomerRefusal(BaseModel):
    transaction_id: str
    campaign_name: str | None = None
    mcc_code: str
    amount: Decimal
    purchased_at: datetime
    code: str
    reason: str
    causes: list[str]  # для not_eligible: какие условия не выполнены


class CustomerWaiting(BaseModel):
    """Покупка, которую разбирают на странице «Операции»."""

    kind: Literal["unpaid", "dead_letter"]
    transaction_id: str | None = None
    since: datetime


class CustomerOffer(BaseModel):
    recommendation_id: uuid.UUID
    campaign_name: str
    mcc_code: str
    cashback_rate: Decimal
    status: Literal["PENDING", "ACCEPTED", "DECLINED", "EXPIRED", "SNOOZE"]
    offered_at: datetime
    responded_at: datetime | None = None
    expires_at: datetime
    used_by: str | None = None  # покупка, на которую предложение потрачено


class CustomerCampaign(BaseModel):
    campaign_id: uuid.UUID
    name: str
    causes: list[str]  # пусто — кампания клиенту положена


class CustomerErasure(BaseModel):
    """Запрос обезличить клиента (миграция 031)."""

    request_id: uuid.UUID
    status: Literal["WAITING", "DONE", "CANCELLED"]
    # Пока ждёт — номер в банке; после — номер, под которым остался журнал.
    customer: str
    reason: str
    requested_by_email: str
    requested_at: datetime
    finished_at: datetime | None = None
    # payout — ждёт выплаты начисленного, operations — решения на странице
    # «Операции»; пусто — исполнится ближайшей ночью.
    waits_for: list[Literal["payout", "operations"]]


class CustomerErasureCreate(BaseModel):
    # Повторённый номер — подтверждение.
    number: Annotated[str, Field(max_length=64), AfterValidator(_no_nul)]
    reason: Reason


class CustomerCard(BaseModel):
    user_id: uuid.UUID
    external_id: str
    segment: str | None = None
    rfm_score: int | None = None
    registered_at: datetime
    consent: Literal["GRANTED", "REVOKED", "PENDING"] | None = None
    consent_at: datetime | None = None
    anonymised_at: datetime | None = None  # это уже не клиент, а журнал о нём
    erasure: CustomerErasure | None = None  # запрос, который ждёт исполнения
    excluded_mcc: list[str]
    money: CustomerMoney
    rows_shown: int  # предел каждого списка ниже
    accruals: list[CustomerAccrual]
    refusals: list[CustomerRefusal]
    waiting: list[CustomerWaiting]
    offers: list[CustomerOffer]
    campaigns: list[CustomerCampaign]


# ---------------------------------------------------------------------------
# Журнал действий сотрудников
# ---------------------------------------------------------------------------
class StaffChange(BaseModel):
    """Поле, которое изменило действие; ``was`` = null — раньше значения не было."""

    label: str
    # Как показать значение; opaque — только сам факт изменения.
    kind: Literal[
        "text",
        "role",
        "flag",
        "money",
        "percent",
        "share",
        "moment",
        "list",
        "segments",
        "categories",
        "opaque",
    ]
    was: Any = None
    now: Any = None


class StaffActionItem(BaseModel):
    action_id: int
    at: datetime
    email: str  # «командой» — действие выполнено на сервере, а не в админке
    name: str | None = None  # как сотрудника зовут сейчас
    action: str
    title: str
    target: str | None = None
    changes: list[StaffChange]
    note: str | None = None


class StaffJournal(BaseModel):
    actions: list[StaffActionItem]
    more: bool  # есть и более ранние: продолжить с before = последний action_id
