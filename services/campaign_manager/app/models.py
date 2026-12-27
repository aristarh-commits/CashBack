"""SQLAlchemy 2.0 ORM models — mirrors db_migrations/001_init_oltp.py."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL, UUID
from sqlalchemy.dialects.postgresql import ENUM as PGEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

# Доля бюджета, после которой кампания новых предложений не делает.
OFFERS_BUDGET_SHARE = Decimal("0.9")

# ---------------------------------------------------------------------------
# PostgreSQL ENUM types — created by Alembic migration 001; here we just
# attach to the existing types via ``create_type=False``.
# ---------------------------------------------------------------------------
campaign_status_enum = PGEnum(
    "DRAFT",
    "ACTIVE",
    "PAUSED",
    "COMPLETED",
    name="campaign_status",
    create_type=False,
)

recommendation_status_enum = PGEnum(
    "PENDING",
    "ACCEPTED",
    "DECLINED",
    "EXPIRED",
    "SNOOZE",
    name="recommendation_response_status",
    create_type=False,
)

consent_status_enum = PGEnum(
    "GRANTED",
    "REVOKED",
    "PENDING",
    name="consent_status",
    create_type=False,
)

accrual_status_enum = PGEnum(
    "PENDING",
    "PAID",
    name="accrual_status",
    create_type=False,
)

ab_experiment_status_enum = PGEnum(
    "DRAFT",
    "ACTIVE",
    "STOPPED",
    name="ab_experiment_status",
    create_type=False,
)

ab_event_type_enum = PGEnum(
    "IMPRESSION",
    "CLICK",
    "CONVERSION",
    name="ab_event_type",
    create_type=False,
)

admin_role_enum = PGEnum(
    "ADMIN",
    "MARKETER",
    "ANALYST",
    "SUPPORT",
    name="admin_role",
    create_type=False,
)

delivery_channel_enum = PGEnum(
    "PUSH",
    "SMS",
    "EMAIL",
    "IN_APP",
    name="delivery_channel",
    create_type=False,
)


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------
class AdminUser(Base):
    """Пользователь админ-панели (миграции 002 и 008, фаза 15 / этап B)."""

    __tablename__ = "admin_users"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    full_name: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(admin_role_enum, default="ANALYST")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Миграция 008 (B20, B35): принудительная смена пароля и версия токенов —
    # смена роли/статуса/пароля увеличивает её и гасит выданные токены.
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    token_version: Mapped[int] = mapped_column(Integer, default=0)
    password_changed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Миграция 032: одноразовый код при входе (app/login_code.py). Ключ
    # зашифрован; пока не подтверждён кодом, входа он не меняет.
    totp_secret: Mapped[Optional[str]] = mapped_column(Text)
    totp_confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    totp_last_step: Mapped[Optional[int]] = mapped_column(BigInteger)

    @property
    def login_code_set(self) -> bool:
        return self.totp_confirmed_at is not None


class MlLimit(Base):
    """Бизнес-ограничение ML-рекомендаций на сегментную корзину
    (миграция 004, фаза 18). Строка ``__global__`` — глобальный выключатель."""

    __tablename__ = "ml_limits"

    segment_bucket: Mapped[str] = mapped_column(String(32), primary_key=True)
    min_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    max_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    daily_budget: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    auto_approve: Mapped[bool] = mapped_column(Boolean, default=False)
    risk_level: Mapped[str] = mapped_column(String(16), default="medium")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RolePermission(Base):
    """Матрица прав per-роль (миграция 007, фаза 26).

    ``permissions`` — JSONB {ключ_права: bool}. Строка ADMIN неизменяема."""

    __tablename__ = "role_permissions"

    role: Mapped[str] = mapped_column(String(16), primary_key=True)
    permissions: Mapped[dict] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[Optional[str]] = mapped_column(String(255))


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(64), unique=True)
    segment_id: Mapped[Optional[int]] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Миграция 009: RFM-квинтиль 1..5 (5 — лучший), NULL — неизвестен
    # (фильтр rfm_min/rfm_max кампании такого клиента не пропускает).
    rfm_score: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    # Миграция 031: это уже не клиент, а номер, под которым остался его журнал.
    anonymised_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CashbackCampaign(Base):
    __tablename__ = "cashback_campaigns"

    campaign_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    target_segment_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    cashback_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2))
    min_transaction_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    budget_total: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    budget_spent: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=Decimal("0"))
    status: Mapped[str] = mapped_column(campaign_status_enum, default="DRAFT")
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    allowed_channels: Mapped[list[str]] = mapped_column(ARRAY(Text))
    require_existing_behavior: Mapped[bool] = mapped_column(Boolean, default=False)
    rate_tiers: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Поля визарда (миграция 006, фаза 22).
    # daily_limit — «больше не платить за покупки этого дня» (по Москве), как
    # только начисления за них его достигли (eligible_campaigns +
    # AccrualEngine, этап C, B22; миграция 016); статус кампании при этом не
    # меняется. auto_pause — прежний флаг визарда: хранится и отдаётся, но на
    # поведение больше не влияет (оно всегда такое, как при auto_pause=true).
    daily_limit: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    auto_pause: Mapped[bool] = mapped_column(Boolean, default=True)
    rfm_min: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    rfm_max: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("admin_users.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    # Доля подходящих клиентов, которым кампанию не предлагают: с их тратами
    # сравнивают траты остальных (миграция 028, eligible_campaigns).
    control_share: Mapped[Decimal] = mapped_column(
        Numeric(3, 2), default=Decimal("0"), server_default="0"
    )
    # Потолок кэшбэка за покупку и на клиента в месяц (миграция 029,
    # purchase_cashback); NULL — без предела.
    max_cashback_per_purchase: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    max_cashback_per_month: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    # Миграция 009 (B24): кампанию с историей не удаляют, а архивируют —
    # архивные скрыты из списков и не участвуют в eligibility.
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Миграция 032: черновик отправляет на запуск один сотрудник, запускает
    # другой. Правка черновика отправку сбрасывает.
    submitted_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.user_id", ondelete="SET NULL")
    )
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.user_id", ondelete="SET NULL")
    )
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    return_reason: Mapped[Optional[str]] = mapped_column(Text)

    @property
    def offers_stopped(self) -> bool:
        """Остались последние 10 % бюджета: они — для уже принятых предложений, новых
        нет. То же правило — ``campaign_budget_reserved`` (миграция 033)."""
        return self.budget_spent >= self.budget_total * OFFERS_BUDGET_SHARE

    categories: Mapped[list[CampaignCategory]] = relationship(
        back_populates="campaign",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("budget_spent <= budget_total", name="ck_campaign_budget"),
        CheckConstraint("end_date >= start_date", name="ck_campaign_dates"),
        CheckConstraint(
            "approved_by <> created_by AND approved_by <> submitted_by",
            name="ck_campaign_two_people",
        ),
    )


class CampaignChange(Base):
    """Пополнение бюджета и продление срока запущенной кампании (миграция 034):
    один сотрудник просит, другой решает. ``*_to`` NULL — не меняется."""

    __tablename__ = "campaign_changes"

    change_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("cashback_campaigns.campaign_id", ondelete="RESTRICT")
    )
    status: Mapped[str] = mapped_column(Text, default="PENDING")
    budget_from: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    budget_to: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    end_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_to: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.user_id", ondelete="SET NULL")
    )
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.user_id", ondelete="SET NULL")
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reason: Mapped[Optional[str]] = mapped_column(Text)


class CampaignCategory(Base):
    __tablename__ = "campaign_categories"

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cashback_campaigns.campaign_id", ondelete="CASCADE"),
        primary_key=True,
    )
    mcc_code: Mapped[str] = mapped_column(CHAR(4), primary_key=True)
    min_transaction_amount: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))

    campaign: Mapped[CashbackCampaign] = relationship(back_populates="categories")


class Recommendation(Base):
    __tablename__ = "recommendations"

    recommendation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
    )
    # Миграция 009 (B24): удаление кампании не стирает её рекомендации.
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cashback_campaigns.campaign_id", ondelete="RESTRICT"),
    )
    mcc_code: Mapped[str] = mapped_column(CHAR(4))
    model_score: Mapped[float] = mapped_column(REAL)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    response_status: Mapped[str] = mapped_column(
        recommendation_status_enum,
        default="PENDING",
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Миграция 003 (фаза 16): когда и по какому каналу клиент отреагировал.
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    channel: Mapped[Optional[str]] = mapped_column(delivery_channel_enum)


class UserConsent(Base):
    __tablename__ = "user_consents"

    consent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
    )
    consent_type: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(consent_status_enum, default="PENDING")
    document_version: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CashbackAccrual(Base):
    __tablename__ = "cashback_accruals"

    accrual_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.user_id", ondelete="CASCADE"),
    )
    # Миграция 009 (B24): журнал начислений переживает кампанию (RESTRICT).
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("cashback_campaigns.campaign_id", ondelete="RESTRICT"),
    )
    # Миграция 009 (B45): принятый оффер оплачивается не больше одного раза;
    # NULL — старые и сидированные начисления.
    recommendation_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("recommendations.recommendation_id", ondelete="RESTRICT"),
        nullable=True,
    )
    transaction_id: Mapped[str] = mapped_column(String(128))
    mcc_code: Mapped[str] = mapped_column(CHAR(4))
    transaction_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    cashback_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    status: Mapped[str] = mapped_column(accrual_status_enum, default="PENDING")
    accrued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Миграция 015: время покупки (NULL — начислено до неё) и когда сотрудник
    # подтвердил зачисление (NULL — ещё не выплачено).
    transaction_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Миграция 021: сколько от покупки вернули; cashback_amount уже уменьшен.
    refunded_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), server_default="0")

    __table_args__ = (
        UniqueConstraint("transaction_id", "campaign_id", name="uq_accrual_transaction_campaign"),
        UniqueConstraint("recommendation_id", name="uq_accrual_recommendation"),
    )


# ---------------------------------------------------------------------------
# A/B testing — table 20
# ---------------------------------------------------------------------------
class ABExperiment(Base):
    __tablename__ = "ab_experiments"

    experiment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    status: Mapped[str] = mapped_column(ab_experiment_status_enum, default="DRAFT")
    target_metric: Mapped[str] = mapped_column(String(64))
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_date: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    variants: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)


class ABVariant(Base):
    __tablename__ = "ab_variants"

    variant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ab_experiments.experiment_id", ondelete="CASCADE"),
    )
    name: Mapped[str] = mapped_column(String(64))
    traffic_weight: Mapped[float] = mapped_column(Float)
    strategy_class: Mapped[str] = mapped_column(String(255))
    strategy_params: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # Контроль, с которым сравниваются остальные варианты (миграция 010, B34).
    is_control: Mapped[bool] = mapped_column(Boolean, default=False)


class ABAssignment(Base):
    __tablename__ = "ab_assignments"

    assignment_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    experiment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ab_experiments.experiment_id", ondelete="CASCADE"),
    )
    variant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ab_variants.variant_id", ondelete="CASCADE"),
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ABEvent(Base):
    __tablename__ = "ab_events"

    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ab_assignments.assignment_id", ondelete="CASCADE"),
    )
    event_type: Mapped[str] = mapped_column(ab_event_type_enum)
    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revenue: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2), nullable=True)
    # Показанное или принятое предложение (миграция 022).
    recommendation_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("recommendations.recommendation_id", ondelete="SET NULL"),
        nullable=True,
    )


class StaffAction(Base):
    """Журнал действий сотрудников (миграция 036, app/journal.py): строки только
    добавляются."""

    __tablename__ = "staff_actions"

    action_id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    actor_email: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    target_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    changes: Mapped[list[dict]] = mapped_column(JSONB)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
