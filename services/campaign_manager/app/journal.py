"""Журнал действий сотрудников: запись и слова для неё (миграция 036).

``record`` зовут до ``commit`` самого действия: запись уходит той же
транзакцией, поэтому действия без следа в журнале не бывает. Читает журнал
страница администратора (``app/api/journal.py``).

Что не пишется: продление сеанса и выход, назначение клиента в эксперимент —
это не решения сотрудника, — и отказы: неудачные входы остаются в логах, иначе
перебор паролей забил бы журнал чужими адресами. Паролей и ключей здесь нет ни
в каком виде, а клиент назван только своим UUID (см. миграцию).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AdminUser, StaffAction

if TYPE_CHECKING:  # security → login_code → journal
    from app.security import AuthUser

# Действие, выполненное командой на сервере: кто за консолью, неизвестно.
COMMAND = "командой"

ACTIONS: dict[str, str] = {
    "session.login": "Вход",
    "user.created": "Учётка создана",
    "user.updated": "Учётка изменена",
    "user.password_reset": "Пароль сброшен",
    "user.password_changed": "Свой пароль изменён",
    "user.code_set": "Одноразовый код настроен",
    "user.code_reset": "Одноразовый код сброшен",
    "role.updated": "Права роли изменены",
    "campaign.created": "Кампания создана",
    "campaign.edited": "Черновик изменён",
    "campaign.submitted": "Отправлена на запуск",
    "campaign.launched": "Запуск подтверждён",
    "campaign.returned": "Возвращена на доработку",
    "campaign.paused": "Приостановлена",
    "campaign.resumed": "Возобновлена",
    "campaign.completed": "Завершена",
    "campaign.archived": "Убрана в архив",
    "campaign.deleted": "Кампания удалена",
    "campaign.change_requested": "Запрошено изменение кампании",
    "campaign.change_approved": "Изменение кампании подтверждено",
    "campaign.change_rejected": "Изменение кампании отклонено",
    "campaign.change_withdrawn": "Изменение кампании отозвано",
    "experiment.created": "Эксперимент создан",
    "experiment.started": "Эксперимент запущен",
    "experiment.stopped": "Эксперимент остановлен",
    "limits.updated": "ML-лимиты изменены",
    "limits.switched": "Рекомендации модели: включение",
    "customer.viewed": "Открыта карточка клиента",
    "customer.erasure_requested": "Запрошено обезличивание",
    "customer.erasure_cancelled": "Обезличивание отменено",
    "payout.created": "Реестр выплат сформирован",
    "payout.downloaded": "Файл для банка скачан",
    "payout.confirmed": "Зачисление подтверждено",
    "payout.cancelled": "Реестр выплат отменён",
    "operation.retry": "Операции: повторить",
    "operation.close": "Операции: закрыть",
    "operation.reopen": "Операции: отменить закрытие",
}

# Фильтр страницы → первые части кодов.
GROUPS: dict[str, tuple[str, ...]] = {
    "staff": ("user", "role"),
    "campaigns": ("campaign", "experiment", "limits"),
    "money": ("payout", "operation"),
    "customers": ("customer",),
    "sessions": ("session",),
}

# Поле → (подпись, как показать значение; см. StaffChange.kind).
FIELDS: dict[str, tuple[str, str]] = {
    "ip": ("IP-адрес", "text"),
    "full_name": ("Имя", "text"),
    "role": ("Роль", "role"),
    "is_active": ("Доступ", "flag"),
    # права роли
    "dashboard": ("Дашборд — просмотр", "flag"),
    "campaigns_view": ("Кампании — просмотр", "flag"),
    "campaigns_create": ("Кампании — создание", "flag"),
    "campaigns_edit": ("Кампании — редактирование", "flag"),
    "campaigns_approve": ("Кампании — подтверждение запуска и изменений", "flag"),
    "campaigns_delete": ("Кампании — удаление", "flag"),
    "analytics": ("Аналитика — просмотр", "flag"),
    "customers": ("Клиенты — личные данные", "flag"),
    "payouts": ("Выплаты — реестры и зачисление", "flag"),
    "users": ("Пользователи — управление", "flag"),
    # кампания
    "name": ("Название", "text"),
    "target_segment_ids": ("Сегменты", "segments"),
    "cashback_rate": ("Ставка", "percent"),
    "min_transaction_amount": ("Минимальная покупка", "money"),
    "budget_total": ("Бюджет", "money"),
    "start_date": ("Начало", "moment"),
    "end_date": ("Окончание", "moment"),
    "allowed_channels": ("Каналы", "list"),
    "require_existing_behavior": ("Только тем, кто уже покупает в категории", "flag"),
    "rate_tiers": ("Ставки по сумме покупки", "opaque"),
    "daily_limit": ("Дневной лимит", "money"),
    "max_cashback_per_purchase": ("Предел кэшбэка за покупку", "money"),
    "max_cashback_per_month": ("Предел кэшбэка клиенту в месяц", "money"),
    "auto_pause": ("Автопауза", "flag"),
    "rfm_min": ("RFM от", "text"),
    "rfm_max": ("RFM до", "text"),
    "control_share": ("Контрольная группа", "share"),
    "mcc_codes": ("Категории", "categories"),
    "min_tx_amounts": ("Минимумы по категориям", "opaque"),
    # ML-лимиты
    "min_rate": ("Ставка от", "percent"),
    "max_rate": ("Ставка до", "percent"),
    "daily_budget": ("Дневной бюджет", "money"),
    "auto_approve": ("Автоодобрение", "flag"),
    "risk_level": ("Риск", "text"),
    "enabled": ("Рекомендации модели", "flag"),
    # выплаты
    "clients": ("Клиентов", "text"),
    "amount": ("Сумма", "money"),
    "not_credited": ("Не зачислено клиентам", "text"),
    # операции
    "unpaid": ("Покупки без кэшбэка", "list"),
    "dead_letter": ("Отложенные покупки", "list"),
    "quarantine": ("Файлы загрузки", "list"),
}


def _plain(value: Any) -> Any:
    """Значение в виде, который понимает JSON."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def diff(was: Mapping[str, Any], now: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Поля ``now``, которые отличаются от ``was``."""
    return [
        {"field": field, "was": _plain(was.get(field)), "now": _plain(value)}
        for field, value in now.items()
        if was.get(field) != value
    ]


def record(
    session: AsyncSession,
    who: AuthUser | AdminUser | None,
    action: str,
    target: str | None = None,
    *,
    target_id: uuid.UUID | int | str | None = None,
    changes: list[dict[str, Any]] | None = None,
    note: str | None = None,
) -> None:
    """Добавить запись в текущую транзакцию. ``who=None`` — команда на сервере."""
    session.add(
        StaffAction(
            actor_id=uuid.UUID(str(who.user_id)) if who else None,
            actor_email=who.email if who else COMMAND,
            action=action,
            target=target,
            target_id=None if target_id is None else str(target_id),
            changes=changes or [],
            note=note,
        )
    )
