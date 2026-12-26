/**
 * Адаптеры backend ↔ UI для второго дизайна (Cashback2).
 *
 * Бэкенд оперирует UUID-кампаниями, децильными сегментами (int 1–10) и
 * Decimal-строками; UI — 5 именованными сегментами и числами. Все
 * преобразования собраны здесь, чтобы страницы не знали о wire-формате.
 */
import type {
  AudienceFilters,
  CampaignEffect,
  Campaign,
  CampaignChange,
  CampaignCreatePayload,
  CampaignStats,
  FunnelResponse,
  MccCategoryRef,
  RateTier,
  RecommendationResponse,
  SegmentMatrixCell,
  SegmentRef,
} from '@/shared/api/types';
import { MCC_CATEGORIES, SEGMENTS } from '@/data/mockData';

// ── Сегменты: децили 1–10 (БД) ↔ 5 именованных корзин (UI) ─────────────────
// Decile 10 — самые ценные клиенты. Группировка — витринная условность
// демо-стенда: сумма клиентов по корзинам покрывает все децили.
export const SEGMENT_BUCKETS: Record<string, number[]> = {
  premium:  [9, 10],
  mass:     [5, 6, 7, 8],
  young:    [3, 4],
  senior:   [2],
  business: [1],
};

const DECILE_TO_BUCKET: Record<number, string> = {};
for (const [bucket, ids] of Object.entries(SEGMENT_BUCKETS)) {
  for (const id of ids) DECILE_TO_BUCKET[id] = bucket;
}

export function bucketsFromSegmentIds(ids: number[]): string[] {
  const seen = new Set<string>();
  for (const id of ids || []) {
    const b = DECILE_TO_BUCKET[id];
    if (b) seen.add(b);
  }
  // порядок — как в mockData.SEGMENTS, чтобы чипы выглядели стабильно
  return SEGMENTS.map(s => s.id).filter(id => seen.has(id));
}

export function segmentIdsFromBuckets(buckets: string[], original?: number[] | null): number[] {
  // B51: у сегмента, выбранного и до правки, остаются ИСХОДНЫЕ децили —
  // кампания на дециль 9 не расширяется до «премиума» 9–10 при сохранении
  // черновика; новый сегмент в форме — все его децили.
  const before = new Set(original ?? []);
  const kept = new Set(bucketsFromSegmentIds(original ?? []));
  const out: number[] = [];
  for (const b of buckets || []) {
    const ids = SEGMENT_BUCKETS[b] ?? [];
    out.push(...(kept.has(b) ? ids.filter(id => before.has(id)) : ids));
  }
  return [...new Set(out)].sort((a, b) => a - b);
}

// ── MCC-справочник (расширяет mockData категориями сидера) ──────────────────
const EXTRA_MCC: Record<string, string> = {
  '5732': 'Электроника',
  '5651': 'Одежда',
  '5411': 'Супермаркеты',
};

export function mccName(code: string): string {
  return (
    MCC_CATEGORIES.find(m => m.code === code)?.name ||
    EXTRA_MCC[code] ||
    `MCC ${code}`
  );
}

// ── Справочники live-режима (фаза 21) ───────────────────────────────────────
/** SegmentRef (wire) → форма сегмента для страниц ({id,name,count}). */
export function segmentsFromApi(
  rows: SegmentRef[],
): Array<{ id: string; name: string; count: number; deciles: number[] }> {
  return (rows || []).map(r => ({
    id: r.id, name: r.name, count: r.count, deciles: r.deciles ?? [],
  }));
}

/** MccCategoryRef (wire) → форма категории ({code,name,icon}); icon — имя
 *  Lucide (фаза 27: страницы рендерят его через <Icon name/>). */
export function mccFromApi(
  rows: MccCategoryRef[],
): Array<{ code: string; name: string; icon: string }> {
  return (rows || []).map(r => ({ code: r.code, name: r.name, icon: r.icon }));
}

// ── Кампании ────────────────────────────────────────────────────────────────
const num = (v: string | number | null | undefined): number => {
  if (v == null) return 0;
  const n = typeof v === 'number' ? v : parseFloat(v);
  return Number.isFinite(n) ? n : 0;
};

/** {mcc: "500.00"} → {mcc: 500} для формы визарда. */
function minTxFromApi(raw?: Record<string, string> | null): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [code, amt] of Object.entries(raw || {})) out[code] = num(amt);
  return out;
}

/** Что добавил кэшбэк кампании; числа есть, только когда их хватает для вывода. */
export interface UiEffect {
  state: CampaignEffect['state'];
  offeredClients: number;
  controlClients: number;
  /** Средние траты на клиента группы в категориях кампании. */
  offeredAvg: number | null;
  controlAvg: number | null;
  extra: number | null;
  extraLow: number | null;
  extraHigh: number | null;
  /** Дополнительных покупок на 1 ₽ кэшбэка — только у доказанного прироста. */
  extraPerRuble: number | null;
  breakEvenPct: number | null;
}

function effectFromApi(e: CampaignEffect): UiEffect {
  const money = (v: string | null) => (v === null ? null : num(v));
  return {
    state: e.state,
    offeredClients: e.offered_clients,
    controlClients: e.control_clients,
    offeredAvg: money(e.offered_avg),
    controlAvg: money(e.control_avg),
    extra: money(e.extra_amount),
    extraLow: money(e.extra_low),
    extraHigh: money(e.extra_high),
    extraPerRuble: e.extra_per_ruble,
    breakEvenPct: e.break_even_pct,
  };
}

/** Форма кампании, которую рендерят страницы (расширение MockCampaign). */
/** Кто готовил запуск и кто его подтвердил. id: число в демо, UUID в live. */
export interface UiLaunch {
  author?: string | null;
  submittedBy?: string | number | null;
  submittedByName?: string | null;
  /** Есть — черновик ждёт подтверждения. */
  submittedAt?: string | null;
  approvedByName?: string | null;
  approvedAt?: string | null;
  returnReason?: string | null;
}

/** Пополнение бюджета или продление срока после запуска; `*To` null — не меняется. */
export interface UiChange {
  id: string;
  status: 'pending' | 'approved' | 'rejected' | 'withdrawn';
  budgetFrom: number;
  budgetTo: number | null;
  endFrom: string;
  endTo: string | null;
  requestedBy: string | number | null;
  requestedByName: string | null;
  requestedAt: string;
  decidedByName: string | null;
  decidedAt: string | null;
  /** Почему отклонили. */
  reason: string | null;
}

/** Что просят изменить: только новое. */
export interface UiChangeRequest { budget?: number; endDate?: string }

export interface UiCampaign {
  id: string | number;
  name: string;
  status: 'active' | 'paused' | 'completed' | 'draft';
  startDate: string;
  endDate: string;
  cashbackRate: number;
  budget: number;
  spent: number;
  /** Остался запас бюджета — для уже принятых предложений; новых нет. */
  offersStopped?: boolean;
  dailyLimit: number;
  /** Потолок кэшбэка, ₽; null/undefined — без предела. */
  maxPerPurchase?: number | null;
  maxPerMonth?: number | null;
  segments: string[];
  categories: string[];
  minTxAmount: number;
  reach: number;
  ctr: number;   // в процентах, как в mock (18.4 = 18.4%)
  /** Нет у черновика и пока статистика кампании не загрузилась. */
  effect?: UiEffect;
  /** Контрольная группа, % подходящих клиентов. */
  controlShare?: number;
  createdBy: string | number | null;
  launch?: UiLaunch;
  /** Последнее — первым. */
  changes?: UiChange[];
  /** UUID-кампания, пришедшая из API (не локальный мок). */
  live?: boolean;
  /** Сырые децили — нужны для round-trip при редактировании черновика. */
  targetSegmentIds?: number[];
  // B51: поля, которых нет в мастере, — сохраняются при правке черновика.
  allowedChannels?: string[] | null;
  requireExistingBehavior?: boolean;
  rateTiers?: RateTier[] | null;
  // Поля визарда (фаза 22).
  autoPause?: boolean;
  rfmMin?: number;
  rfmMax?: number;
  minTxAmounts?: Record<string, number>;
  /** Этап C (B24): ISO-момент архивации; null/undefined — не в архиве. */
  archivedAt?: string | null;
  /** Есть рекомендации или начисления: удалить нельзя, только в архив. */
  hasHistory?: boolean;
  stats?: {
    accepted: number;
    transactions: number;
    cashbackPaid: number;
    revenue: number;
  };
}

/** Форма мастера: у новой кампании ещё нет id, расхода и статистики. */
export type CampaignForm =
  Omit<UiCampaign, 'id' | 'spent' | 'ctr' | 'createdBy'>
  & Partial<Pick<UiCampaign, 'id' | 'spent' | 'ctr' | 'createdBy'>>;

/** Лимиты ML по корзинам сегментов ({premium: {...}, ...}). */
export type UiMlLimits = Record<string, {
  minCashback: number;
  maxCashback: number;
  dailyBudget: number;
  autoApprove: boolean;
  riskLevel: 'low' | 'medium' | 'high';
}>;

const day = (iso: string) => iso.slice(0, 10);
/** Последний день кампании включается целиком. */
const endOfDay = (d: string) => `${d}T23:59:59Z`;

function changeFromApi(c: CampaignChange): UiChange {
  return {
    id: c.change_id,
    status: c.status.toLowerCase() as UiChange['status'],
    budgetFrom: num(c.budget_from),
    budgetTo: c.budget_to === null ? null : num(c.budget_to),
    endFrom: day(c.end_from),
    endTo: c.end_to === null ? null : day(c.end_to),
    requestedBy: c.requested_by,
    requestedByName: c.requested_by_name,
    requestedAt: c.requested_at,
    decidedByName: c.decided_by_name,
    decidedAt: c.decided_at,
    reason: c.reason,
  };
}

export function changeToPayload(change: UiChangeRequest) {
  return {
    ...(change.budget !== undefined ? { budget_total: String(change.budget) } : {}),
    ...(change.endDate !== undefined ? { end_date: endOfDay(change.endDate) } : {}),
  };
}

export function campaignFromApi(c: Campaign, stats?: CampaignStats | null): UiCampaign {
  return {
    id: c.campaign_id,
    name: c.name,
    status: (c.status || 'DRAFT').toLowerCase() as UiCampaign['status'],
    startDate: (c.start_date || '').slice(0, 10),
    endDate: (c.end_date || '').slice(0, 10),
    cashbackRate: num(c.cashback_rate),
    budget: num(c.budget_total),
    spent: num(c.budget_spent),
    offersStopped: c.offers_stopped,
    dailyLimit: num(c.daily_limit),         // фаза 22: реальный дневной лимит
    maxPerPurchase: c.max_cashback_per_purchase == null ? null : num(c.max_cashback_per_purchase),
    maxPerMonth: c.max_cashback_per_month == null ? null : num(c.max_cashback_per_month),
    segments: bucketsFromSegmentIds(c.target_segment_ids),
    categories: c.mcc_codes || [],
    minTxAmount: num(c.min_transaction_amount),
    reach: stats?.reach ?? 0,
    ctr: stats ? Math.round(stats.ctr * 1000) / 10 : 0,
    effect: stats && c.status !== 'DRAFT' ? effectFromApi(stats.effect) : undefined,
    controlShare: Math.round(num(c.control_share) * 100),
    createdBy: c.created_by,
    launch: {
      author: c.launch.author,
      submittedBy: c.launch.submitted_by,
      submittedByName: c.launch.submitted_by_name,
      submittedAt: c.launch.submitted_at,
      approvedByName: c.launch.approved_by_name,
      approvedAt: c.launch.approved_at,
      returnReason: c.launch.return_reason,
    },
    changes: c.changes.map(changeFromApi),
    live: true,
    targetSegmentIds: c.target_segment_ids,
    allowedChannels: c.allowed_channels ?? null,
    requireExistingBehavior: c.require_existing_behavior ?? false,
    rateTiers: c.rate_tiers ?? null,
    // Поля визарда (фаза 22) — для round-trip при редактировании черновика.
    autoPause: c.auto_pause ?? true,
    rfmMin: c.rfm_min ?? undefined,
    rfmMax: c.rfm_max ?? undefined,
    minTxAmounts: minTxFromApi(c.min_tx_amounts),
    archivedAt: c.archived_at ?? null,
    // История (B24) — рекомендации (impressions) или начисления
    // (transactions), ровно как проверка DELETE в сервисе; без статистики
    // судим по расходу бюджета. Последнее слово за бэкендом: DELETE
    // кампании с историей — 409.
    hasHistory: stats
      ? stats.impressions > 0 || stats.transactions > 0
      : num(c.budget_spent) > 0,
    stats: stats
      ? {
          accepted: stats.accepted,
          transactions: stats.transactions,
          cashbackPaid: num(stats.cashback_paid),
          revenue: num(stats.revenue),
        }
      : undefined,
  };
}

/** Весь диапазон 1–5 — «без фильтра» (null). Иначе кампания с нетронутыми
 *  ползунками не досталась бы новым клиентам: RFM-квантиля у них ещё нет. */
function rfmBounds(form: Pick<CampaignForm, 'rfmMin' | 'rfmMax'>) {
  const [min, max] = [form.rfmMin ?? 1, form.rfmMax ?? 5];
  return min <= 1 && max >= 5
    ? { rfm_min: null, rfm_max: null }
    : { rfm_min: min, rfm_max: max };
}

/** Условия, от которых зависит охват. */
export function audienceFilters(form: CampaignForm): AudienceFilters {
  return {
    segment_ids: segmentIdsFromBuckets(form.segments || [], form.targetSegmentIds),
    ...rfmBounds(form),
    mcc_codes: [...(form.categories || [])].sort(),
    control_share: (form.controlShare ?? 0) / 100,
  };
}

/** Форма мастера кампаний (Campaigns.tsx wizard) → payload API. */
export function campaignToPayload(form: CampaignForm): CampaignCreatePayload {
  const minTxRaw: Record<string, number> = form.minTxAmounts || {};
  const minTxValues = Object.values(minTxRaw).map(Number).filter(Number.isFinite);
  const minTx = minTxValues.length ? Math.min(...minTxValues) : (form.minTxAmount ?? null);
  // Per-категорийные суммы (фаза 22): только валидные, как строки-Decimal.
  const perCat: Record<string, string> = {};
  for (const [code, amt] of Object.entries(minTxRaw)) {
    if (Number.isFinite(Number(amt))) perCat[code] = String(amt);
  }
  return {
    name: form.name,
    target_segment_ids: segmentIdsFromBuckets(form.segments || [], form.targetSegmentIds),
    cashback_rate: String(form.cashbackRate),
    min_transaction_amount: minTx != null ? String(minTx) : null,
    budget_total: String(form.budget),
    start_date: `${form.startDate}T00:00:00Z`,
    end_date: endOfDay(form.endDate),
    // B51: мастер этих полей не показывает — у новой кампании значения по
    // умолчанию, у редактируемой — как были (раньше правка их затирала).
    allowed_channels: form.allowedChannels ?? ['ONLINE', 'POS', 'MOBILE'],
    require_existing_behavior: form.requireExistingBehavior ?? false,
    rate_tiers: form.rateTiers ?? null,
    mcc_codes: form.categories || [],
    // Поля визарда (фаза 22).
    daily_limit: form.dailyLimit != null ? String(form.dailyLimit) : null,
    max_cashback_per_purchase: form.maxPerPurchase != null ? String(form.maxPerPurchase) : null,
    max_cashback_per_month: form.maxPerMonth != null ? String(form.maxPerMonth) : null,
    auto_pause: form.autoPause ?? true,
    ...rfmBounds(form),
    control_share: String((form.controlShare ?? 0) / 100),
    min_tx_amounts: Object.keys(perCat).length ? perCat : null,
  };
}

// ── Воронка ─────────────────────────────────────────────────────────────────
const FUNNEL_STAGE_RU: Record<string, string> = {
  target_audience: 'Целевая аудитория',
  received: 'Получили предложение',
  opened: 'Открыли',
  accepted: 'Приняли',
  transacted: 'Совершили транзакцию',
  cashback_paid: 'Получили кэшбэк',
};

const FUNNEL_COLORS = [
  'oklch(0.55 0.18 230)',
  'oklch(0.55 0.18 220)',
  'oklch(0.55 0.18 210)',
  'oklch(0.55 0.18 200)',
  'oklch(0.55 0.18 190)',
  'oklch(0.60 0.18 160)',
];

export interface UiFunnelStage {
  stage: string;
  color: string;
  value: number;
  pending: boolean;
}

export function funnelFromApi(resp: FunnelResponse): UiFunnelStage[] {
  return (resp.steps || []).map((s, i) => ({
    stage: FUNNEL_STAGE_RU[s.name] || s.name,
    color: FUNNEL_COLORS[i] ?? FUNNEL_COLORS[FUNNEL_COLORS.length - 1],
    value: s.count,
    pending: !!s.pending,   // фаза 24: pending с сервера
  }));
}

// ── Сводные KPI (фаза 24) ───────────────────────────────────────────────────
export interface UiKpis {
  count: number;
  reach: number;
  spent: number;
  budget: number;
  ctr: number;              // в процентах (18.4)
  // % к предыдущему периоду; null — база мала для сравнения (B11) → «—».
  trends: { reach: number | null; spent: number | null; ctr: number | null };
  accrued: number;          // начислено за период и сегмент, ₽ (B50)
  hasData: boolean;
}

export function kpiFromApi(resp: import('./types').KpiResponse): UiKpis {
  return {
    count: resp.campaigns_count,
    reach: resp.reach,
    spent: num(resp.spent),
    budget: num(resp.budget),
    ctr: Math.round((resp.avg_ctr ?? 0) * 1000) / 10,  // доля → %
    trends: {
      reach: resp.trends?.reach ?? null,
      spent: resp.trends?.spent ?? null,
      ctr: resp.trends?.ctr ?? null,
    },
    accrued: num(resp.accrued ?? 0),
    hasData: !!resp.has_data,
  };
}

// ── Динамика принятых предложений (фаза 16) ─────────────────────────────────
/** Pivot точек API в строки Recharts: {date: 'DD.MM', premium: n, ...}. */
export function trendFromApi(resp: import('./types').DailyTrendResponse):
  Array<Record<string, string | number>> | null {
  const points = resp?.points || [];
  if (points.length === 0) return null;

  const byDate = new Map<string, Record<string, string | number>>();
  for (const p of points) {
    const [, m, d] = p.date.split('-');
    const label = `${d}.${m}`;
    if (!byDate.has(p.date)) {
      byDate.set(p.date, {
        date: label, premium: 0, mass: 0, young: 0, senior: 0, business: 0,
      });
    }
    byDate.get(p.date)![p.segment_bucket] = p.accepted;
  }
  return [...byDate.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([, row]) => row);
}

// ── Каналы доставки (фаза 16) ───────────────────────────────────────────────
const CHANNEL_LABELS: Record<string, string> = {
  PUSH: 'Push', SMS: 'SMS', EMAIL: 'Email', IN_APP: 'App',
};

/** ChannelStats API → формат ChannelsView ({channel, sent, opened, converted}). */
export function channelsFromApi(stats: import('./types').ChannelStats[]):
  Array<{ channel: string; sent: number; opened: number; converted: number; pending: boolean }> | null {
  if (!stats || stats.length === 0) return null;
  const order = ['PUSH', 'SMS', 'EMAIL', 'IN_APP'];
  return [...stats]
    .sort((a, b) => order.indexOf(a.channel) - order.indexOf(b.channel))
    .map(s => ({
      channel: CHANNEL_LABELS[s.channel] ?? s.channel,
      sent: s.sent,
      opened: s.opened,
      converted: s.converted,
      pending: !!s.pending,   // фаза 24: pending с сервера
    }));
}

// ── Матрица сегмент × категория ─────────────────────────────────────────────
export interface UiMatrix {
  segments: string[];
  categories: string[];
  values: number[][]; // values[segmentIdx][categoryIdx], проценты 0–100
  // Конверсия, % от принявших: оплаченные / принятые (B50; в демо — модель).
  conversion?: number[][];
  rows: Array<Record<string, string | number>>; // формат MccHeatmap
}

const pct = (part: number, whole: number) =>
  whole > 0 ? Math.max(0, Math.min(100, Math.round((part / whole) * 100))) : 0;

/**
 * Сворачивает децильные ячейки бэкенда в матрицу «5 корзин × категории»,
 * где значение — CTR (%) с весом по показам, а conversion — доля принятых
 * предложений, по которым прошла покупка с кэшбэком.
 */
export function matrixFromApi(cells: SegmentMatrixCell[]): UiMatrix | null {
  if (!cells || cells.length === 0) return null;

  const bucketNames = SEGMENTS.map(s => s.name);
  const bucketKeys = SEGMENTS.map(s => s.id);

  const mccCodes = [...new Set(cells.map(c => c.mcc_code))].sort();
  const categories = mccCodes.map(mccName);

  // (bucket, mcc) → {impressions, accepted, converted}
  const agg = new Map<string, { imp: number; acc: number; conv: number }>();
  for (const cell of cells) {
    const bucket = DECILE_TO_BUCKET[cell.segment_id];
    if (!bucket) continue;
    const key = `${bucket}|${cell.mcc_code}`;
    const cur = agg.get(key) ?? { imp: 0, acc: 0, conv: 0 };
    cur.imp += cell.impressions;
    cur.acc += cell.accepted;
    cur.conv += cell.converted ?? 0;
    agg.set(key, cur);
  }

  const grid = (f: (c: { imp: number; acc: number; conv: number }) => number) =>
    bucketKeys.map(bucket => mccCodes.map(code => {
      const cur = agg.get(`${bucket}|${code}`);
      return cur ? f(cur) : 0;
    }));
  const values = grid(c => pct(c.acc, c.imp));
  const conversion = grid(c => pct(c.conv, c.acc));

  const rows = mccCodes.map((code, ci) => {
    const row: Record<string, string | number> = { category: mccName(code) };
    bucketKeys.forEach((bucket, si) => { row[bucket] = values[si][ci]; });
    return row;
  });

  return { segments: bucketNames, categories, values, conversion, rows };
}

// ── SHAP-объяснения ─────────────────────────────────────────────────────────
const FEATURE_RU: Array<[RegExp, (m: RegExpMatchArray) => string]> = [
  [/^mcc_(\d{4})_cnt(?:_(\d+)d)?$/, m => `Число покупок: ${mccName(m[1])}${m[2] ? ` (${m[2]} дн.)` : ''}`],
  [/^mcc_(\d{4})_sum(?:_(\d+)d)?$/, m => `Сумма покупок: ${mccName(m[1])}${m[2] ? ` (${m[2]} дн.)` : ''}`],
  [/^mcc_(\d{4})_.*$/, m => `Активность: ${mccName(m[1])}`],
  [/^recency_days?$/, () => 'Дней с последней покупки'],
  [/^frequency(_total)?(_\d+d)?$/, () => 'Частота транзакций'],
  [/^monetary(_total)?(_\d+d)?$/, () => 'Суммарные траты'],
  [/^txn_cnt(_(\d+)d)?$/, m => `Число транзакций${m[2] ? ` (${m[2]} дн.)` : ''}`],
  [/^avg_(txn|check|amount).*$/, () => 'Средний чек'],
  [/^evening_ratio$/, () => 'Доля вечерних покупок'],
  [/^weekend_ratio$/, () => 'Доля покупок в выходные'],
  [/^online_ratio$/, () => 'Доля онлайн-покупок'],
  [/^segment(_id)?$/, () => 'Сегмент клиента'],
];

/** Сырое значение признака → человекочитаемая строка (фаза 18). */
export function formatFeatureValue(name: string, value: number | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  if (/_ratio$/.test(name)) return `${Math.round(value * 100)}%`;
  if (/recency_days?/.test(name)) return `${Math.round(value)} дн.`;
  if (/(_sum|monetary|avg_(txn|check|amount))/.test(name)) {
    return `₽${Math.round(value).toLocaleString('ru')}`;
  }
  if (/(_cnt|txn_cnt|frequency)/.test(name)) {
    return `${Math.round(value).toLocaleString('ru')} шт.`;
  }
  return Number.isInteger(value) ? String(value) : value.toFixed(2);
}

export function humanizeFeature(name: string): string {
  for (const [re, fmt] of FEATURE_RU) {
    const m = name.match(re);
    if (m) return fmt(m);
  }
  return name;
}

/** Форма, которую рендерит Explanations.tsx (RECOMMENDATIONS[id]). */
export interface UiExplanation {
  title: string;
  rationale: string;
  baseValue: number;
  prediction: number;
  confidence: number;
  altRecs: string[];
  shap: Array<{ feature: string; value: string; shap: number; desc: string }>;
  modelVersion?: string | null;
}

const clampProb = (p: number) => Math.max(0.01, Math.min(0.99, p));
const logit = (p: number) => Math.log(p / (1 - p));
const sigmoid = (x: number) => 1 / (1 + Math.exp(-x));

export function explanationFromApi(resp: RecommendationResponse): UiExplanation | null {
  const items = resp.recommendations || [];
  if (items.length === 0) return null;
  const top = items[0];

  const values = top.feature_values || {};
  // Фаза 25: интерпретации признаков с сервера (magnitude+direction), иначе
  // общий текст по знаку вклада.
  const interp = resp.feature_interpretations || {};
  // B51: SHAP TreeExplainer у LightGBM — в log-odds, а force plot и
  // waterfall рисуют п.п. вероятности от базы к предсказанию. Переводим:
  // вклад_i = shap_i · Δp / Δlogit (Δ — от базы к предсказанию), сумма всех
  // признаков ровно = prediction − base; хвост вне топ-5 — «Остальные
  // признаки», чтобы полоса сходилась к предсказанию.
  const prediction = clampProb(top.score);
  const factors = Object.entries(top.top_factors || {})
    .sort(([, a], [, b]) => Math.abs(b) - Math.abs(a));
  const logOddsSum = factors.reduce((acc, [, impact]) => acc + impact, 0);
  const baseValue = resp.base_value != null
    ? clampProb(resp.base_value)
    : clampProb(sigmoid(logit(prediction) - logOddsSum));   // старый контракт
  const dLogit = logit(prediction) - logit(baseValue);
  const perLogit = Math.abs(dLogit) > 1e-6
    ? (prediction - baseValue) / dLogit
    : baseValue * (1 - baseValue);                            // dp/dlogit в базе
  const shap = factors.map(([feature, impact]) => ({
    feature: humanizeFeature(feature),
    // Фаза 18: API отдаёт сырые значения топ-факторов — форматируем
    // по типу признака (суммы — ₽, доли — %, счётчики — штуки).
    value: formatFeatureValue(feature, values[feature]),
    shap: Math.round(impact * perLogit * 10000) / 10000,
    desc: interp[feature]
      ?? (impact >= 0 ? 'повышает вероятность принятия' : 'снижает вероятность принятия'),
  }));
  const rest = Math.round((prediction - baseValue - shap.reduce((a, f) => a + f.shap, 0)) * 10000) / 10000;
  if (Math.abs(rest) >= 0.001) {
    shap.push({
      feature: 'Остальные признаки',
      value: '—',
      shap: rest,
      desc: 'суммарный вклад признаков вне топ-5',
    });
  }

  // Фаза 25: base_value/confidence/rationale/alt_recs — с сервера;
  // при их отсутствии (старый контракт) синтезируем на клиенте, как раньше.
  const margin = items.length > 1 ? top.score - items[1].score : 0.2;
  const confidence = resp.confidence != null
    ? resp.confidence
    : Math.max(0.5, Math.min(0.99, 0.5 + margin * 2));
  const altRecs = (resp.alt_recs && resp.alt_recs.length)
    ? resp.alt_recs
    : items.slice(1, 4).map(
        it => `Кэшбэк на «${mccName(it.mcc_code)}» — score ${(it.score * 100).toFixed(0)}%`,
      );

  return {
    title: `Кэшбэк на «${mccName(top.mcc_code)}»`,
    rationale: resp.rationale
      || (top.campaign_id
        ? 'Топ-рекомендация ранжирующей модели, привязана к активной кампании'
        : 'Топ-рекомендация ранжирующей модели (LightGBM, SHAP top-факторы)'),
    baseValue,
    prediction,
    confidence,
    altRecs,
    shap,
    modelVersion: resp.model_version,
  };
}

/** MlCustomer (wire) → форма клиента для левой панели Explanations. */
export function mlCustomersFromApi(rows: import('./types').MlCustomer[]): Array<{
  id: string; name: string; segment: string; age: string; city: string;
  ltv: string; tenure: string; avatar: string; prediction: number;
}> {
  return (rows || []).map(c => ({
    id: c.customer_id,
    name: c.name,
    segment: c.segment,
    age: '—', city: 'из БД', ltv: '—', tenure: '—',
    avatar: (c.name || 'КЛ').replace(/[^A-Za-zА-Яа-я]/g, '').slice(0, 2).toUpperCase() || 'КЛ',
    prediction: c.prediction,
  }));
}
