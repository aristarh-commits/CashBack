"""Статические справочники платформы (фаза 21).

Единый источник для сегментов и MCC-категорий: раньше эти данные были
захардкожены на фронте (``mockData.ts``) и дублировались в трёх местах.
Теперь фронт читает их из ``GET /reference/*``.

Имена сегментов и порядок корзин — витринные (децильная раскладка живёт в
``app.segments.SEGMENT_BUCKETS``). MCC-иконки заданы **именами** (Lucide),
не emoji: фронт мапит имя на SVG-компонент (фаза 27), стенд остаётся
единым по стилю иконографики.
"""

from __future__ import annotations

# Русские витринные имена сегментных корзин (ключи — как в SEGMENT_BUCKETS).
SEGMENT_NAMES: dict[str, str] = {
    "premium": "Премиум",
    "mass": "Массовый",
    "young": "Молодежь",
    "senior": "Средний класс",
    "business": "Бизнес",
}

# Справочник MCC: code → (человекочитаемое имя, имя Lucide-иконки).
# 12 категорий (контракт design_handoff, API.md). Только MCC, которые знают
# модель и симулятор (TOP30_MCC tx_simulator, POPULAR_FALLBACK генератора
# кандидатов) и витрина mobile_api: кампанию на MCC вне этого словаря
# никогда бы не порекомендовали (B52 — так было с 5999, 5045, 5600, 5251,
# 5122; тест test_reference_mcc_vocabulary).
MCC_CATEGORIES: list[dict[str, str]] = [
    {"code": "5411", "name": "Супермаркеты", "icon": "shopping-cart"},
    {"code": "5912", "name": "Аптеки", "icon": "pill"},
    {"code": "5541", "name": "АЗС", "icon": "fuel"},
    {"code": "5812", "name": "Рестораны", "icon": "utensils"},
    {"code": "5311", "name": "Универмаги", "icon": "store"},
    {"code": "7011", "name": "Отели", "icon": "hotel"},
    {"code": "4111", "name": "Транспорт", "icon": "bus"},
    {"code": "5732", "name": "Электроника", "icon": "laptop"},
    {"code": "5651", "name": "Одежда", "icon": "shirt"},
    {"code": "7832", "name": "Кинотеатры", "icon": "clapperboard"},
    {"code": "5814", "name": "Фастфуд", "icon": "sandwich"},
    {"code": "5942", "name": "Книги", "icon": "book-open"},
]

# Алкоголь, табак, азартные игры: не предлагаются никому, поэтому и кампанию на
# них создать нельзя (CampaignCreate). Тот же список — в recommendation_api и
# mobile_api; совпадение держит test_reference_mcc_vocabulary.
NOT_OFFERED_MCC: tuple[str, ...] = ("5921", "5993", "7995")
