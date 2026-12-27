// frontend/src/data/mockData.ts
// Локальный импорт mock-данных из второго дизайна (Cashback2.zip).
// Используется страницами как fallback, когда API не отдаёт данных
// (новый стенд / Adminer ещё не наполнен через `make seed-demo`).

import type { UiEffect, UiLaunch } from "@/shared/api/adapters";

export interface UserRecord {
  id: number;
  name: string;
  email: string;
  role: "admin" | "marketer" | "analyst" | "support";
  avatar: string;
  lastLogin: string;
}

export const USERS: UserRecord[] = [
  { id: 1, name: "Аристарх Панин",    email: "a.petrov@bank.ru",    role: "admin",      avatar: "АП", lastLogin: "01.05.2026 09:12" },
  { id: 2, name: "Мария Соколова",    email: "m.sokolova@bank.ru",  role: "marketer",   avatar: "МС", lastLogin: "01.05.2026 08:45" },
  { id: 3, name: "Дмитрий Иванов",    email: "d.ivanov@bank.ru",    role: "analyst",    avatar: "ДИ", lastLogin: "30.04.2026 17:33" },
  { id: 4, name: "Ольга Новикова",    email: "o.novikova@bank.ru",  role: "marketer",   avatar: "ОН", lastLogin: "30.04.2026 14:20" },
  { id: 5, name: "Сергей Козлов",     email: "s.kozlov@bank.ru",    role: "analyst",    avatar: "СК", lastLogin: "29.04.2026 11:05" },
  { id: 6, name: "Наталья Лебедева",  email: "n.lebedeva@bank.ru",  role: "marketer",   avatar: "НЛ", lastLogin: "28.04.2026 16:50" },
  { id: 7, name: "Елена Морозова",   email: "e.morozova@bank.ru",  role: "support",    avatar: "ЕМ", lastLogin: "28.04.2026 10:31" },
];

export const ROLE_LABELS: Record<UserRecord["role"], string> = {
  admin: "Администратор", marketer: "Маркетолог", analyst: "Аналитик", support: "Поддержка",
};

export const PERMISSIONS: Record<UserRecord["role"], Record<string, boolean>> = {
  admin:    { dashboard: true,  campaigns_view: true,  campaigns_create: true,  campaigns_edit: true,  campaigns_approve: true,  campaigns_delete: true,  analytics: true,  customers: true,  payouts: true,  users: true  },
  marketer: { dashboard: true,  campaigns_view: true,  campaigns_create: true,  campaigns_edit: true,  campaigns_approve: true,  campaigns_delete: false, analytics: false, customers: false, payouts: false, users: false },
  analyst:  { dashboard: true,  campaigns_view: true,  campaigns_create: false, campaigns_edit: false, campaigns_approve: false, campaigns_delete: false, analytics: true,  customers: false, payouts: false, users: false },
  support:  { dashboard: false, campaigns_view: false, campaigns_create: false, campaigns_edit: false, campaigns_approve: false, campaigns_delete: false, analytics: false, customers: true,  payouts: false, users: false },
};

// Копия справочника reference_data.py: коды, названия, иконки (имена Lucide) и
// порядок — первые 12 мастер кампаний показывает сразу. Совпадение держит
// test_reference_mcc_vocabulary (campaign_manager).
export const MCC_CATEGORIES = [
  { code: "5411", name: "Супермаркеты", icon: "shopping-cart" },
  { code: "5912", name: "Аптеки", icon: "pill" },
  { code: "5541", name: "АЗС", icon: "fuel" },
  { code: "5812", name: "Рестораны", icon: "utensils" },
  { code: "5311", name: "Универмаги", icon: "store" },
  { code: "7011", name: "Отели", icon: "hotel" },
  { code: "4111", name: "Транспорт", icon: "bus" },
  { code: "5732", name: "Электроника", icon: "laptop" },
  { code: "5651", name: "Одежда", icon: "shirt" },
  { code: "7832", name: "Кинотеатры", icon: "clapperboard" },
  { code: "5814", name: "Фастфуд", icon: "sandwich" },
  { code: "5942", name: "Книги", icon: "book-open" },
  { code: "5499", name: "Бакалея", icon: "shopping-basket" },
  { code: "5462", name: "Пекарни", icon: "croissant" },
  { code: "4121", name: "Такси", icon: "car-taxi-front" },
  { code: "5611", name: "Мужская одежда", icon: "shirt" },
  { code: "5621", name: "Женская одежда", icon: "shirt" },
  { code: "5641", name: "Детская одежда", icon: "baby" },
  { code: "5691", name: "Магазины одежды", icon: "shirt" },
  { code: "5722", name: "Бытовая техника", icon: "refrigerator" },
  { code: "5712", name: "Мебель", icon: "sofa" },
  { code: "5200", name: "Товары для дома", icon: "hammer" },
  { code: "5331", name: "Универсамы", icon: "store" },
  { code: "5300", name: "Оптовые клубы", icon: "package" },
  { code: "4814", name: "Связь", icon: "phone" },
  { code: "4900", name: "ЖКХ", icon: "house-plug" },
  { code: "4829", name: "Денежные переводы", icon: "arrow-left-right" },
  { code: "5995", name: "Зоотовары", icon: "paw-print" },
  { code: "5945", name: "Игрушки и хобби", icon: "toy-brick" },
  { code: "5947", name: "Подарки", icon: "gift" },
  { code: "5970", name: "Товары для творчества", icon: "palette" },
  { code: "5946", name: "Фототовары", icon: "camera" },
  { code: "7230", name: "Салоны красоты", icon: "scissors" },
  { code: "7211", name: "Прачечные", icon: "washing-machine" },
  { code: "7299", name: "Бытовые услуги", icon: "wrench" },
  { code: "7538", name: "Автосервис", icon: "wrench" },
  { code: "5599", name: "Автотовары", icon: "car" },
  { code: "4131", name: "Автобусы", icon: "bus" },
  { code: "4511", name: "Авиабилеты", icon: "plane" },
  { code: "8011", name: "Врачи", icon: "stethoscope" },
  { code: "8021", name: "Стоматология", icon: "smile" },
  { code: "8062", name: "Больницы", icon: "hospital" },
  { code: "8099", name: "Медуслуги", icon: "heart-pulse" },
  { code: "8211", name: "Образование", icon: "graduation-cap" },
  { code: "8999", name: "Профуслуги", icon: "briefcase" },
  { code: "8398", name: "Благотворительность", icon: "heart-handshake" },
  { code: "5933", name: "Ломбарды", icon: "gem" },
];

export const SEGMENTS = [
  { id: "premium",   name: "Премиум",        count: 124500 },
  { id: "mass",      name: "Массовый",       count: 892000 },
  { id: "young",     name: "Молодежь",       count: 340000 },
  { id: "senior",    name: "Средний класс",  count: 210000 },
  { id: "business",  name: "Бизнес",         count: 87000  },
];

export interface MockCampaign {
  id: number;
  name: string;
  status: "active" | "paused" | "completed" | "draft";
  startDate: string;
  endDate: string;
  cashbackRate: number;
  budget: number;
  spent: number;
  dailyLimit: number;
  maxPerPurchase?: number;
  maxPerMonth?: number;
  segments: string[];
  categories: string[];
  minTxAmount: number;
  reach: number;
  ctr: number;
  effect?: UiEffect;
  controlShare: number;
  createdBy: number;
  launch?: UiLaunch;
}

export const CAMPAIGNS: MockCampaign[] = [
  { id: 1, name: "Летний кэшбэк — Супермаркеты", status: "active",   startDate: "2026-04-01", endDate: "2026-06-30", cashbackRate: 5,  budget: 5000000, spent: 2340000, dailyLimit: 100000, maxPerPurchase: 2000, maxPerMonth: 5000, segments: ["premium", "mass"],     categories: ["5411"], minTxAmount: 500,  reach: 892000,  ctr: 18.4, createdBy: 2, controlShare: 10,
    effect: { state: "positive", offeredClients: 892000, controlClients: 99100, offeredAvg: 6412, controlAvg: 6403, extra: 8028000, extraLow: 5100000, extraHigh: 10956000, extraPerRuble: 3.43, breakEvenPct: 29.1 } },
  { id: 2, name: "Аптечный кэшбэк — Премиум",    status: "active",   startDate: "2026-03-15", endDate: "2026-05-31", cashbackRate: 7,  budget: 2000000, spent: 1650000, dailyLimit: 50000,  segments: ["premium"],              categories: ["5912"], minTxAmount: 300,  reach: 124500,  ctr: 24.1, createdBy: 2, controlShare: 10,
    effect: { state: "unclear", offeredClients: 124500, controlClients: 13800, offeredAvg: 2140, controlAvg: 2131, extra: 1120500, extraLow: -860000, extraHigh: 3101000, extraPerRuble: null, breakEvenPct: null } },
  { id: 3, name: "АЗС — Молодежь и Массовый",    status: "paused",   startDate: "2026-04-15", endDate: "2026-07-15", cashbackRate: 3,  budget: 3000000, spent: 780000,  dailyLimit: 80000,  segments: ["young", "mass"],        categories: ["5541"], minTxAmount: 1000, reach: 1232000, ctr: 12.7, createdBy: 4, controlShare: 0,
    effect: { state: "no_control", offeredClients: 0, controlClients: 0, offeredAvg: null, controlAvg: null, extra: null, extraLow: null, extraHigh: null, extraPerRuble: null, breakEvenPct: null } },
  { id: 4, name: "Рестораны выходного дня",      status: "completed",startDate: "2026-02-01", endDate: "2026-03-31", cashbackRate: 10, budget: 1500000, spent: 1500000, dailyLimit: 30000,  segments: ["premium", "young"],     categories: ["5812"], minTxAmount: 1500, reach: 464500,  ctr: 31.2, createdBy: 2, controlShare: 10,
    effect: { state: "positive", offeredClients: 464500, controlClients: 51600, offeredAvg: 5208, controlAvg: 5199, extra: 4180500, extraLow: 2190000, extraHigh: 6171000, extraPerRuble: 2.79, breakEvenPct: 35.9 } },
  { id: 5, name: "Электроника — Бизнес",         status: "draft",    startDate: "2026-05-15", endDate: "2026-08-15", cashbackRate: 4,  budget: 4000000, spent: 0,       dailyLimit: 120000, segments: ["business"],             categories: ["5732"], minTxAmount: 5000, reach: 87000,   ctr: 0,    createdBy: 4, controlShare: 10,
    launch: { author: "Ольга Новикова", submittedBy: 4, submittedByName: "Ольга Новикова", submittedAt: "2026-05-01T09:40:00+03:00" } },
];

export const MATRIX_DATA = {
  segments: ["Премиум", "Массовый", "Молодежь", "Средний класс", "Бизнес"],
  categories: ["Супермаркеты", "Аптеки", "АЗС", "Рестораны", "Электроника", "Одежда", "Транспорт"],
  values: [
    [91, 88, 55, 72, 60, 80, 42],
    [78, 62, 70, 48, 40, 55, 60],
    [65, 40, 80, 88, 75, 92, 85],
    [80, 90, 35, 30, 20, 40, 50],
    [45, 30, 85, 60, 90, 25, 70],
  ],
};

export function computeActivityMatrix(
  campaign: Pick<MockCampaign, "segments" | "categories"> | null, period: "7d" | "30d" | "90d" = "30d") {
  const periodMult = ({ "7d": 0.62, "30d": 1.00, "90d": 1.12 } as Record<string, number>)[period] || 1;
  let s = period === "7d" ? 7 : period === "90d" ? 91 : 31;
  const rng = () => { s = (s * 16807) % 2147483647; return (s - 1) / 2147483646; };

  const SEG_NAME_BY_ID: Record<string, string> = Object.fromEntries(SEGMENTS.map(seg => [seg.id, seg.name]));
  const CAT_NAME_BY_CODE: Record<string, string> = Object.fromEntries(
    MCC_CATEGORIES.map(cat => [cat.code, cat.name]));
  const SEG_KEY_BY_NAME: Record<string, string> = {
    "Премиум": "premium", "Массовый": "mass", "Молодежь": "young",
    "Средний класс": "senior", "Бизнес": "business",
  };

  const activeSegNames = new Set<string>();
  const activeCatNames = new Set<string>();
  if (campaign) {
    campaign.segments.forEach((id: string) => { if (SEG_NAME_BY_ID[id]) activeSegNames.add(SEG_NAME_BY_ID[id]); });
    campaign.categories.forEach((code: string) => { if (CAT_NAME_BY_CODE[code]) activeCatNames.add(CAT_NAME_BY_CODE[code]); });
  }

  const values = MATRIX_DATA.values.map((segRow, si) => {
    const segName = MATRIX_DATA.segments[si];
    const inSeg = activeSegNames.has(segName);
    return segRow.map((v, ci) => {
      const catName = MATRIX_DATA.categories[ci];
      const inCat = activeCatNames.has(catName);
      let base = v;
      if (campaign && inSeg && inCat) base = v * 1.15;
      const variation = 0.96 + rng() * 0.08;
      return Math.max(0, Math.min(99, Math.round(base * periodMult * variation)));
    });
  });

  const rows = MATRIX_DATA.categories.map((cat, ci) => {
    const row: Record<string, string | number> = { category: cat };
    MATRIX_DATA.segments.forEach((segName, si) => {
      const key = SEG_KEY_BY_NAME[segName];
      if (key) row[key] = values[si][ci];
    });
    return row;
  });

  return {
    segments: MATRIX_DATA.segments,
    categories: MATRIX_DATA.categories,
    values, rows,
    activeSegments: activeSegNames,
    activeCategories: activeCatNames,
  };
}
