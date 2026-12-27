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
# Все 47 категорий, по которым бывают предложения: тот же набор у
# recommendation_api (OFFERED_MCC) и mobile_api. Кампанию на MCC вне словаря
# никогда бы не порекомендовали (B52 — так было с 5999, 5045, 5600, 5251, 5122;
# тест test_reference_mcc_vocabulary). Первые 12 — самые ходовые (контракт
# design_handoff, API.md): мастер кампаний показывает сразу их, остальные — по
# кнопке или поиску, поэтому порядок важен.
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
    {"code": "5499", "name": "Бакалея", "icon": "shopping-basket"},
    {"code": "5462", "name": "Пекарни", "icon": "croissant"},
    {"code": "4121", "name": "Такси", "icon": "car-taxi-front"},
    {"code": "5611", "name": "Мужская одежда", "icon": "shirt"},
    {"code": "5621", "name": "Женская одежда", "icon": "shirt"},
    {"code": "5641", "name": "Детская одежда", "icon": "baby"},
    {"code": "5691", "name": "Магазины одежды", "icon": "shirt"},
    {"code": "5722", "name": "Бытовая техника", "icon": "refrigerator"},
    {"code": "5712", "name": "Мебель", "icon": "sofa"},
    {"code": "5200", "name": "Товары для дома", "icon": "hammer"},
    {"code": "5331", "name": "Универсамы", "icon": "store"},
    {"code": "5300", "name": "Оптовые клубы", "icon": "package"},
    {"code": "4814", "name": "Связь", "icon": "phone"},
    {"code": "4900", "name": "ЖКХ", "icon": "house-plug"},
    {"code": "4829", "name": "Денежные переводы", "icon": "arrow-left-right"},
    {"code": "5995", "name": "Зоотовары", "icon": "paw-print"},
    {"code": "5945", "name": "Игрушки и хобби", "icon": "toy-brick"},
    {"code": "5947", "name": "Подарки", "icon": "gift"},
    {"code": "5970", "name": "Товары для творчества", "icon": "palette"},
    {"code": "5946", "name": "Фототовары", "icon": "camera"},
    {"code": "7230", "name": "Салоны красоты", "icon": "scissors"},
    {"code": "7211", "name": "Прачечные", "icon": "washing-machine"},
    {"code": "7299", "name": "Бытовые услуги", "icon": "wrench"},
    {"code": "7538", "name": "Автосервис", "icon": "wrench"},
    {"code": "5599", "name": "Автотовары", "icon": "car"},
    {"code": "4131", "name": "Автобусы", "icon": "bus"},
    {"code": "4511", "name": "Авиабилеты", "icon": "plane"},
    {"code": "8011", "name": "Врачи", "icon": "stethoscope"},
    {"code": "8021", "name": "Стоматология", "icon": "smile"},
    {"code": "8062", "name": "Больницы", "icon": "hospital"},
    {"code": "8099", "name": "Медуслуги", "icon": "heart-pulse"},
    {"code": "8211", "name": "Образование", "icon": "graduation-cap"},
    {"code": "8999", "name": "Профуслуги", "icon": "briefcase"},
    {"code": "8398", "name": "Благотворительность", "icon": "heart-handshake"},
    {"code": "5933", "name": "Ломбарды", "icon": "gem"},
]

# Алкоголь, табак, азартные игры: не предлагаются никому, поэтому и кампанию на
# них создать нельзя (CampaignCreate). Тот же список — в recommendation_api и
# mobile_api; совпадение держит test_reference_mcc_vocabulary.
NOT_OFFERED_MCC: tuple[str, ...] = ("5921", "5993", "7995")
