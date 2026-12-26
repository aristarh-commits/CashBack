"""Когда платят кэшбэк: 1-го числа месяца, следующего за месяцем покупки.

То же правило показывает клиенту mobile_api (``_payout_date`` в ``api/mobile.py``).
Месяц начинается в полночь по ``CASHBACK_PAYOUT_TIMEZONE``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo


def month_start(now: datetime, tz: tzinfo) -> datetime:
    return now.astimezone(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def payout_date(since: date, today: date) -> date:
    """Выплата за покупку, о которой узнали в день ``since``.

    Не позже сегодняшнего дня — срок наступил, и деньги уже переводят."""
    return max(next_month(since), today.replace(day=1))
