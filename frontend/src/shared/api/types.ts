/**
 * Hand-written TypeScript types for the backend payloads.
 *
 * For full type safety run `bash scripts/generate-api-types.sh` to refresh
 * `src/shared/api/generated/*.ts` from each FastAPI service's
 * `/openapi.json`. The hand-written types below stay as a stable contract
 * the UI can rely on while a backend service is offline.
 */

// ── Campaign Manager ────────────────────────────────────────────────────────
export type CampaignStatus = 'DRAFT' | 'ACTIVE' | 'PAUSED' | 'COMPLETED';

export interface RateTier {
  min_amount: number;
  max_amount: number | null;
  rate: number;
}

export interface CampaignCreatePayload {
  name: string;
  target_segment_ids: number[];
  cashback_rate: string | number;
  min_transaction_amount?: string | number | null;
  budget_total: string | number;
  start_date: string;     // ISO 8601
  end_date: string;
  allowed_channels: string[];
  require_existing_behavior?: boolean;
  rate_tiers?: RateTier[] | null;
  mcc_codes: string[];
  // Поля визарда (фаза 22).
  daily_limit?: string | number | null;
  /** Потолок кэшбэка; null — без предела. */
  max_cashback_per_purchase?: string | number | null;
  max_cashback_per_month?: string | number | null;
  auto_pause?: boolean;
  rfm_min?: number | null;
  rfm_max?: number | null;
  /** Контрольная группа: доля 0…0.5 подходящих клиентов без предложений. */
  control_share?: string | number;
  min_tx_amounts?: Record<string, string | number> | null;
}

/** Кто готовил запуск кампании и кто его подтвердил. */
export interface CampaignLaunch {
  author: string | null;
  submitted_by: string | null;
  submitted_by_name: string | null;
  submitted_at: string | null;
  approved_by_name: string | null;
  approved_at: string | null;
  return_reason: string | null;
}

/** Пополнение бюджета или продление срока после запуска; `*_to` null — не меняется. */
export interface CampaignChange {
  change_id: string;
  status: 'PENDING' | 'APPROVED' | 'REJECTED' | 'WITHDRAWN';
  budget_from: string;
  budget_to: string | null;
  end_from: string;
  end_to: string | null;
  requested_by: string | null;
  requested_by_name: string | null;
  requested_at: string;
  decided_by_name: string | null;
  decided_at: string | null;
  reason: string | null;
}

export interface Campaign {
  campaign_id: string;
  name: string;
  target_segment_ids: number[];
  cashback_rate: string;
  min_transaction_amount: string | null;
  budget_total: string;
  budget_spent: string;
  /** Остались последние 10 % бюджета: новых предложений нет, платят по принятым. */
  offers_stopped: boolean;
  status: CampaignStatus;
  start_date: string;
  end_date: string;
  allowed_channels: string[];
  require_existing_behavior: boolean;
  rate_tiers: RateTier[] | null;
  mcc_codes: string[];
  // Поля визарда (фаза 22).
  daily_limit: string | null;
  max_cashback_per_purchase: string | null;
  max_cashback_per_month: string | null;
  auto_pause: boolean;
  rfm_min: number | null;
  rfm_max: number | null;
  control_share: string;
  created_by: string | null;
  min_tx_amounts?: Record<string, string>;
  /** Этап C (B24): когда кампанию отправили в архив; null — не в архиве. */
  archived_at?: string | null;
  launch: CampaignLaunch;
  /** Последнее — первым. */
  changes: CampaignChange[];
}

export interface CampaignSummary {
  campaign_id: string;
  name: string;
  status: CampaignStatus;
  budget_total: string;
  budget_spent: string;
  cashback_rate: string;
  start_date: string;
  end_date: string;
  mcc_codes: string[];
  archived_at?: string | null;
}

export interface StatusActionResponse {
  campaign_id: string;
  previous: CampaignStatus;
  current: CampaignStatus;
  action: 'activate' | 'pause' | 'complete';
  /** Этап C (B25): кампания активна, но платить начнёт только со start_date. */
  starts_in_future?: boolean;
}

/** Что добавил кэшбэк: клиенты с предложениями против контрольной группы. */
export interface CampaignEffect {
  /** no_control — сравнивать не с кем; collecting — данных мало;
   *  unclear — разница в пределах погрешности. */
  state: 'no_control' | 'collecting' | 'unclear' | 'positive' | 'negative';
  control_share: string;
  computed_at: string | null;
  since: string | null;
  until: string | null;
  offered_clients: number;
  offered_buyers: number;
  offered_avg: string | null;
  control_clients: number;
  control_buyers: number;
  control_avg: string | null;
  /** Покупки, которых без кэшбэка не было бы: оценка и границы 95 %. */
  extra_amount: string | null;
  extra_low: string | null;
  extra_high: string | null;
  cashback: string | null;
  extra_per_ruble: number | null;
  break_even_pct: number | null;
}

export interface CampaignStats {
  campaign_id: string;
  /** Показы: одному клиенту предлагают не раз. */
  impressions: number;
  /** Клиенты, которым предложение показали хотя бы раз. */
  reach: number;
  clicks: number;
  accepted: number;
  transactions: number;
  revenue: string;
  cashback_paid: string;
  ctr: number;
  conversion_rate: number;
  effect: CampaignEffect;
}

/** Охват: кто сможет получить предложение и почему не все из сегментов. */
export interface AudienceEstimate {
  estimated_users: number;
  in_segments: number;
  without_consent: number;
  outside_rfm: number;
  opted_out: number;
  in_control: number;
}

export interface AudienceFilters {
  segment_ids: number[];
  rfm_min: number | null;
  rfm_max: number | null;
  mcc_codes: string[];
  control_share: number;
}

export interface ApplicableCampaign {
  campaign_id: string;
  name: string;
  cashback_rate: number | string;
  remaining_budget: number | string;
  mcc_codes: string[];
}

// ── Analytics ───────────────────────────────────────────────────────────────
export interface FunnelStep {
  name: string;
  count: number;
  drop_off_pct: number;
  pending?: boolean;          // фаза 24: стадия «ждёт данных»
}

export interface FunnelResponse {
  campaign_id: string | null;
  period_days: number;
  steps: FunnelStep[];
}

// ── Aggregated KPIs (фаза 24) ───────────────────────────────────────────────
/** % к предыдущему периоду; null — база слишком мала для сравнения (B11). */
export interface KpiTrends {
  reach: number | null;
  spent: number | null;
  ctr: number | null;
}

export interface KpiResponse {
  campaigns_count: number;
  reach: number;
  spent: string;
  budget: string;
  avg_ctr: number;            // доля 0..1
  trends: KpiTrends;
  accrued?: string;           // начислено за период (Decimal-строка, B50)
  has_data: boolean;
}

export interface SegmentMatrixCell {
  segment_id: number;
  mcc_code: string;
  impressions: number;
  accepted: number;
  ctr: number;
  converted?: number;         // принятые и оплаченные (B50)
}

export interface CohortRetentionCell {
  cohort_month: string;
  period: number;
  active_users: number;
  retention: number;
}

export interface TopCampaignItem {
  campaign_id: string;
  name: string;
  metric: number;
}

export interface DailyTrendPoint {
  date: string;               // YYYY-MM-DD
  segment_bucket: string;     // premium|mass|young|senior|business
  accepted: number;
}

export interface DailyTrendResponse {
  campaign_id: string | null;
  period_days: number;
  points: DailyTrendPoint[];
}

export interface ChannelStats {
  channel: 'PUSH' | 'SMS' | 'EMAIL' | 'IN_APP';
  sent: number;
  opened: number;
  converted: number;
  pending?: boolean;          // фаза 24: отправлено, откликов нет
}

// ── Reference dictionaries (фаза 21) ────────────────────────────────────────
export interface SegmentRef {
  id: string;
  name: string;
  count: number;
  deciles: number[];
}

export interface MccCategoryRef {
  code: string;
  name: string;
  icon: string;   // имя Lucide-иконки (не emoji)
}

// ── A/B testing ─────────────────────────────────────────────────────────────
export type ABStatus = 'DRAFT' | 'ACTIVE' | 'STOPPED';

export interface ABVariantPayload {
  name: string;
  traffic_weight: number;
  strategy_class: string;
  strategy_params?: { top_k?: number } | null;
  /** Контроль эксперимента (B34); не указан ни у одного — первый вариант. */
  is_control?: boolean;
}

export interface ABVariant extends ABVariantPayload {
  variant_id: string;
}

export interface ABExperimentCreatePayload {
  name: string;
  target_metric: string;
  start_date: string;
  end_date?: string | null;
  variants: ABVariantPayload[];
}

export interface ABExperiment {
  experiment_id: string;
  name: string;
  status: ABStatus;
  target_metric: string;
  start_date: string;
  end_date: string | null;
  variants: ABVariant[];
}

export interface ABVariantStats {
  variant_id: string;
  name: string;
  n: number;
  successes: number;
  rate: number;
  /** Кэшбэк по предложениям, которые показал вариант; null — показы с ними не связаны. */
  cashback: string | null;
  purchases: number;
}

export interface ABResults {
  experiment_id: string;
  target_metric: string;
  control: ABVariantStats;
  treatment: ABVariantStats;
  diff: number;
  z: number | null;
  p_value: number | null;
  confidence_interval: [number, number] | null;
  significance: 'significant' | 'trending' | 'no_data';
  /** Кто значимо лучше (B34); null — значимой разницы нет. */
  winner?: 'treatment' | 'control' | null;
}

// ── Recommendations / SHAP ──────────────────────────────────────────────────
export interface RecommendationItem {
  mcc_code: string;
  score: number;
  campaign_id: string | null;
  top_factors: Record<string, number>;
  feature_values?: Record<string, number>;
}

export interface RecommendationResponse {
  user_id: string;
  recommendations: RecommendationItem[];
  model_version: string | null;
  candidates_considered: number;
  serving_group?: string;
  // Расширенный контракт ML-объяснений (фаза 25).
  base_value?: number;
  confidence?: number;
  rationale?: string;
  alt_recs?: string[];
  feature_interpretations?: Record<string, string>;
}

// ── ML-объяснения: ростер клиентов (фаза 25) ────────────────────────────────
export interface MlCustomer {
  customer_id: string;
  name: string;
  segment: string;
  prediction: number;
}
