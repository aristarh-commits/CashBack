"""MCC → category metadata for the mobile UI.

Provides a Russian-language ``category_name`` and a stable ``icon`` slug
that the mobile client expands into a CDN URL via the
``cdn_base_url`` from settings.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MccInfo:
    name: str
    icon: str
    terms_summary: str


# Every code of the feature vector (TOP50_MCC), hence every code the model can
# recommend and tx_simulator can generate. Others fall back to a generic entry.
# ``icon`` is a file on the CDN: categories without a picture of their own use
# "default".
MCC_CATALOG: dict[str, MccInfo] = {
    "5411": MccInfo("Продукты", "groceries", "Кэшбэк начисляется на покупки в супермаркетах."),
    "5499": MccInfo("Бакалея", "groceries", "Покупки в продуктовых лавках и онлайн-магазинах."),
    "5812": MccInfo("Рестораны", "restaurant", "Кэшбэк на оплату счёта в ресторанах и кафе."),
    "5814": MccInfo("Фастфуд", "fastfood", "Покупки в сетях быстрого питания."),
    "5541": MccInfo("АЗС", "fuel", "Заправка на автозаправочных станциях."),
    "5912": MccInfo("Аптеки", "pharmacy", "Покупка лекарств в аптечных сетях."),
    "5311": MccInfo("Универмаги", "department", "Покупки в крупных универмагах."),
    "5651": MccInfo("Одежда", "apparel", "Магазины одежды для всей семьи."),
    "5732": MccInfo("Электроника", "electronics", "Цифровая техника и электроника."),
    "5942": MccInfo("Книги", "book", "Книги и канцелярские товары."),
    "5921": MccInfo("Алкоголь", "alcohol", "Кэшбэк по этой категории не предлагается."),
    "5462": MccInfo("Пекарни", "bakery", "Хлеб, выпечка и десерты."),
    "4111": MccInfo("Транспорт", "transit", "Городской общественный транспорт."),
    "4121": MccInfo("Такси", "taxi", "Поездки на такси через приложения."),
    "4131": MccInfo("Автобусы", "bus", "Междугородние автобусные перевозки."),
    "4814": MccInfo("Связь", "telecom", "Услуги мобильной и стационарной связи."),
    "4829": MccInfo("Денежные переводы", "transfer", "Переводы средств между картами."),
    "4900": MccInfo("ЖКХ", "utilities", "Оплата коммунальных услуг."),
    "7832": MccInfo("Кино", "cinema", "Билеты в кинотеатры."),
    "7011": MccInfo("Отели", "hotel", "Бронирование гостиниц."),
    "7299": MccInfo("Бытовые услуги", "default", "Прочие услуги для дома и быта."),
    "7211": MccInfo("Прачечные", "default", "Стирка и уход за одеждой."),
    "7230": MccInfo("Салоны красоты", "default", "Парикмахерские и салоны красоты."),
    "7538": MccInfo("Автосервис", "default", "Ремонт и обслуживание автомобилей."),
    "7995": MccInfo("Азартные игры", "default", "Кэшбэк по этой категории не предлагается."),
    "8011": MccInfo("Врачи", "default", "Приём врачей и медицинские услуги."),
    "8021": MccInfo("Стоматология", "default", "Услуги стоматологов."),
    "8062": MccInfo("Больницы", "default", "Услуги больниц и клиник."),
    "8099": MccInfo("Медуслуги", "default", "Анализы, диагностика и другие медуслуги."),
    "8211": MccInfo("Образование", "default", "Оплата обучения в школах и на курсах."),
    "8398": MccInfo(
        "Благотворительность", "default", "Пожертвования благотворительным организациям."
    ),
    "8999": MccInfo("Профуслуги", "default", "Услуги специалистов и консультантов."),
    "5993": MccInfo("Табак", "default", "Кэшбэк по этой категории не предлагается."),
    "5995": MccInfo("Зоотовары", "default", "Товары и корм для животных."),
    "5970": MccInfo("Товары для творчества", "default", "Материалы для творчества и рукоделия."),
    "5945": MccInfo("Игрушки и хобби", "default", "Игрушки, игры и товары для хобби."),
    "5947": MccInfo("Подарки", "default", "Подарки, открытки и сувениры."),
    "5946": MccInfo("Фототовары", "default", "Фототехника и аксессуары."),
    "5641": MccInfo("Детская одежда", "apparel", "Одежда для детей и малышей."),
    "5611": MccInfo("Мужская одежда", "apparel", "Магазины мужской одежды."),
    "5621": MccInfo("Женская одежда", "apparel", "Магазины женской одежды."),
    "5691": MccInfo("Магазины одежды", "apparel", "Мужская и женская одежда."),
    "5712": MccInfo("Мебель", "default", "Мебель и товары для интерьера."),
    "5722": MccInfo("Бытовая техника", "default", "Техника для дома и кухни."),
    "5933": MccInfo("Ломбарды", "default", "Покупки в ломбардах."),
    "5200": MccInfo("Товары для дома", "default", "Товары для дома и ремонта."),
    "5599": MccInfo("Автотовары", "default", "Автомобили, запчасти и аксессуары."),
    "5331": MccInfo("Универсамы", "department", "Магазины товаров широкого ассортимента."),
    "5300": MccInfo("Оптовые клубы", "department", "Покупки в магазинах мелкого опта."),
    "4511": MccInfo("Авиабилеты", "default", "Билеты на самолёт."),
}

# Alcohol, tobacco, gambling: not offered to anyone. They stay in the catalog for
# the names in the accrual history. The same list is in recommendation_api and
# campaign_manager (test_reference_mcc_vocabulary there compares the three).
NOT_OFFERED_MCC: tuple[str, ...] = ("5921", "5993", "7995")

# What the customer chooses from.
OFFERED_CATEGORIES: dict[str, MccInfo] = {
    mcc: info for mcc, info in MCC_CATALOG.items() if mcc not in NOT_OFFERED_MCC
}

DEFAULT_INFO = MccInfo(
    "Покупки",
    "default",
    "Кэшбэк действует на товары и услуги указанной категории.",
)

assert all(
    len(info.terms_summary) <= 140 for info in MCC_CATALOG.values()
), "terms_summary must be ≤140 chars for the mobile UI"
assert len(DEFAULT_INFO.terms_summary) <= 140


def lookup(mcc_code: str) -> MccInfo:
    return MCC_CATALOG.get(str(mcc_code).strip(), DEFAULT_INFO)


def icon_url(cdn_base: str, mcc_code: str) -> str:
    return f"{cdn_base.rstrip('/')}/{lookup(mcc_code).icon}.png"
