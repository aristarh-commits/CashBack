/**
 * React-query хуки live-режима.
 *
 * Паттерн: тихий health-пинг (без toast-интерцептора) решает, включать ли
 * запросы к бэкенду. Пока API офлайн, страницы работают на mock-данных —
 * стенд остаётся демонстрируемым без docker-стека.
 */
import { useEffect, useRef, useState } from 'react';
import axios, { type AxiosError } from 'axios';
import {
  keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient,
} from '@tanstack/react-query';

import { campaignApi, campaignKeys } from '@/features/campaigns/api/campaignApi';
import { analyticsApi } from '@/features/analytics/api/analyticsApi';
import { authApi, initialsOf, rolesApi, toUiRole, type AdminRole, type AdminUser } from '@/features/auth/api/authApi';
import { abApi, abKeys } from '@/features/ab-testing/api/abApi';
import { customersApi, customersKeys } from '@/features/customers/api/customersApi';
import { journalApi, journalKeys, type JournalFilter } from '@/features/journal/api/journalApi';
import { operationsApi, operationsKeys } from '@/features/operations/api/operationsApi';
import { payoutsApi, payoutsKeys } from '@/features/payouts/api/payoutsApi';
import { recommendationsApi } from '@/features/recommendations/api/recommendationsApi';
import { campaignClient, httpStatus } from '@/shared/api/client';
import type { components } from '@/shared/api/generated/campaign-manager';
import type {
  AudienceFilters,
  Campaign,
  CampaignStats,
  FunnelResponse,
  KpiResponse,
  MccCategoryRef,
  MlCustomer,
  SegmentMatrixCell,
  SegmentRef,
} from '@/shared/api/types';
import {
  audienceFilters,
  campaignFromApi,
  campaignToPayload,
  changeToPayload,
  channelsFromApi,
  explanationFromApi,
  funnelFromApi,
  kpiFromApi,
  matrixFromApi,
  mccFromApi,
  mlCustomersFromApi,
  segmentsFromApi,
  trendFromApi,
  type CampaignForm,
  type UiCampaign,
  type UiChangeRequest,
  type UiExplanation,
  type UiFunnelStage,
  type UiKpis,
  type UiMatrix,
  type UiMlLimits,
} from '@/shared/api/adapters';
import type { ChangeDecision } from '@/shared/model';

// ── Health (без интерцепторов — не спамит тостами в демо-режиме) ────────────
const quiet = axios.create({ timeout: 3000 });

async function ping(url: string): Promise<boolean> {
  try {
    await quiet.get(url);
    return true;
  } catch {
    return false;
  }
}

export interface ApiHealth {
  campaigns: boolean;
  checked: boolean;
}

// Админка работает только с campaign_manager (ML-объяснения — через его
// /ml/explain), поэтому и live-режим решает его health.
export function useApiHealth(): ApiHealth {
  const q = useQuery({
    queryKey: ['api-health'],
    queryFn: async () => ({
      campaigns: await ping('/api/campaigns/health/live'),
    }),
    refetchInterval: 30_000,
    retry: false,
    staleTime: 25_000,
  });
  return {
    campaigns: q.data?.campaigns ?? false,
    checked: q.isFetched,
  };
}

// ── Кампании: список + статистика ───────────────────────────────────────────
async function fetchCampaignsWithStats(includeArchived: boolean): Promise<UiCampaign[]> {
  const list = await campaignApi.listAll(undefined, 200, includeArchived);
  const stats = await Promise.allSettled(
    list.map((c: Campaign) => campaignApi.getStats(c.campaign_id)),
  );
  return list.map((c: Campaign, i: number) => {
    const s = stats[i];
    return campaignFromApi(c, s.status === 'fulfilled' ? (s.value as CampaignStats) : null);
  });
}

/** Список кампаний; архивные (B24) — только с `includeArchived` («Показать архив»). */
export function useLiveCampaigns(enabled: boolean, includeArchived = false) {
  return useQuery({
    queryKey: campaignKeys.list(includeArchived),
    queryFn: () => fetchCampaignsWithStats(includeArchived),
    enabled,
    retry: 1,
    refetchInterval: 60_000,
    // Тумблер архива меняет ключ: без прошлых данных на время запроса список
    // пропал бы, а UI мигнул бы в демо-режим.
    placeholderData: keepPreviousData,
  });
}

// ── Справочники (фаза 21): сегменты и MCC из единого источника ───────────────
export function useReference(enabled: boolean) {
  const segmentsQ = useQuery({
    queryKey: ['reference', 'segments'],
    queryFn: async () => {
      const { data } = await campaignClient.get<SegmentRef[]>('/reference/segments');
      return segmentsFromApi(data);
    },
    enabled,
    retry: 1,
    staleTime: 60_000,
  });
  const mccQ = useQuery({
    queryKey: ['reference', 'mcc-categories'],
    queryFn: async () => {
      const { data } = await campaignClient.get<MccCategoryRef[]>('/reference/mcc-categories');
      return mccFromApi(data);
    },
    enabled,
    retry: 1,
    staleTime: 3_600_000, // справочник MCC статичен — час
  });
  return {
    segments: segmentsQ.data ?? null,
    mccCategories: mccQ.data ?? null,
  };
}

/**
 * Охват кампании из мастера: сколько клиентов сможет получить предложение.
 * Прежнее число остаётся на экране, пока считается новое; ползунки и галочки
 * не шлют запрос на каждое движение.
 */
export function useAudienceEstimate(form: CampaignForm, enabled: boolean) {
  const current = JSON.stringify(audienceFilters(form));
  const [settled, setSettled] = useState(current);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(current), 300);
    return () => clearTimeout(timer);
  }, [current]);
  const filters: AudienceFilters = JSON.parse(settled);
  const query = useQuery({
    queryKey: campaignKeys.audience(filters),
    queryFn: ({ signal }) => campaignApi.estimateAudience(filters, signal),
    enabled: enabled && filters.segment_ids.length > 0,
    placeholderData: keepPreviousData,
    retry: 1,
    staleTime: 30_000,
  });
  return {
    estimate: query.data ?? null,
    counting: settled !== current || query.isFetching,
    failed: query.isError,
    retry: () => { void query.refetch(); },
  };
}

/** Мутации кампаний: create / update(draft) / смена статуса через FSM /
 *  удаление черновика / архив. */
export function useCampaignOps() {
  const qc = useQueryClient();
  const invalidate = () => qc.invalidateQueries({ queryKey: campaignKeys.all });

  const create = useMutation({
    mutationFn: (form: CampaignForm) => campaignApi.create(campaignToPayload(form)),
    onSuccess: invalidate,
  });
  const update = useMutation({
    mutationFn: ({ id, form }: { id: string; form: CampaignForm }) =>
      campaignApi.update(id, campaignToPayload(form)),
    onSuccess: invalidate,
  });
  const setStatus = useMutation({
    mutationFn: ({ id, action }: { id: string; action: 'activate' | 'pause' | 'complete' }) =>
      campaignApi.updateStatus(id, action),
    onSuccess: invalidate,
  });
  // Обновляем список и при отказе: 409 значит, что на экране старый черновик.
  const submit = useMutation({
    mutationFn: (id: string) => campaignApi.submit(id),
    onSettled: invalidate,
  });
  const approve = useMutation({
    mutationFn: ({ id, submittedAt }: { id: string; submittedAt: string }) =>
      campaignApi.approve(id, submittedAt),
    onSettled: invalidate,
  });
  const sendBack = useMutation({
    mutationFn: ({ id, submittedAt, reason }: { id: string; submittedAt: string; reason: string }) =>
      campaignApi.sendBack(id, submittedAt, reason),
    onSettled: invalidate,
  });
  const requestChange = useMutation({
    mutationFn: ({ id, change }: { id: string; change: UiChangeRequest }) =>
      campaignApi.requestChange(id, changeToPayload(change)),
    onSettled: invalidate,
  });
  const decideChange = useMutation({
    mutationFn: ({ id, changeId, decision }: {
      id: string; changeId: string; decision: ChangeDecision;
    }) => decision.kind === 'reject'
      ? campaignApi.rejectChange(id, changeId, decision.reason)
      : decision.kind === 'approve'
        ? campaignApi.approveChange(id, changeId)
        : campaignApi.withdrawChange(id, changeId),
    onSettled: invalidate,
  });
  const remove = useMutation({
    mutationFn: (id: string) => campaignApi.remove(id),
    onSuccess: invalidate,
  });
  const archive = useMutation({
    mutationFn: (id: string) => campaignApi.archive(id),
    onSuccess: invalidate,
  });
  return {
    create, update, setStatus, submit, approve, sendBack, requestChange, decideChange,
    remove, archive, invalidate,
  };
}

/** UI-статус → FSM-действие бэкенда. */
export function statusToAction(newStatus: string): 'activate' | 'pause' | 'complete' | null {
  if (newStatus === 'active') return 'activate';
  if (newStatus === 'paused') return 'pause';
  if (newStatus === 'completed') return 'complete';
  return null;
}

// ── Состояние live-панели (B10 / B50) ───────────────────────────────────────
/**
 * loading — ответа ещё нет; error — сервер ответил ошибкой или сеть упала
 * (НЕ «данных нет»); empty — успешный ответ без строк; ready — данные есть.
 * В live-режиме демо-данные не подставляются ни в одном из состояний.
 */
export type PanelState = 'loading' | 'error' | 'empty' | 'ready';

export function panelState<T>(
  q: { isError: boolean; data?: T; isFetching?: boolean },
  isEmpty: (data: T) => boolean = d => d == null || (Array.isArray(d) && d.length === 0),
): PanelState {
  // Ошибка повторного запроса при уже показанных данных — тоже ошибка:
  // устаревшие цифры без пометки не лучше демо.
  if (q.isError) return 'error';
  if (q.data === undefined) return 'loading';
  return isEmpty(q.data) ? 'empty' : 'ready';
}

// ── Аналитика ───────────────────────────────────────────────────────────────
// segmentId — витринная корзина (premium/…) или null/'all' без фильтра (фаза 24).
export function useLiveKpis(
  campaignId: string | null,
  periodDays: number,
  segmentId: string | null,
  enabled: boolean,
) {
  return useQuery<UiKpis | null>({
    queryKey: ['analytics', 'kpis', campaignId ?? 'all', periodDays, segmentId ?? 'all'],
    queryFn: async () => {
      const resp: KpiResponse = await analyticsApi.getKpis(campaignId, periodDays, segmentId);
      return kpiFromApi(resp);
    },
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

export function useLiveFunnel(
  campaignId: string | null,
  periodDays: number,
  enabled: boolean,
  segmentId: string | null = null,
) {
  return useQuery<UiFunnelStage[] | null>({
    queryKey: ['analytics', 'funnel', campaignId ?? 'all', periodDays, segmentId ?? 'all'],
    queryFn: async () => {
      const resp: FunnelResponse = await analyticsApi.getFunnel(campaignId, periodDays, segmentId);
      return funnelFromApi(resp);
    },
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

export function useLiveMatrix(
  periodDays: number, enabled: boolean, segmentId: string | null = null,
) {
  return useQuery<UiMatrix | null>({
    queryKey: ['analytics', 'segment-matrix', periodDays, segmentId ?? 'all'],
    queryFn: async () => {
      const cells: SegmentMatrixCell[] = await analyticsApi.getSegmentMatrix(periodDays, segmentId);
      return matrixFromApi(cells);
    },
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

// ── Динамика принятых + каналы (фаза 16) ────────────────────────────────────
export function useLiveTrend(
  campaignId: string | null,
  periodDays: number,
  enabled: boolean,
  segmentId: string | null = null,
) {
  return useQuery({
    queryKey: ['analytics', 'daily-trend', campaignId ?? 'all', periodDays, segmentId ?? 'all'],
    queryFn: async () =>
      trendFromApi(await analyticsApi.getDailyTrend(campaignId, periodDays, segmentId)),
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

export function useLiveChannels(
  campaignId: string | null,
  periodDays: number,
  enabled: boolean,
  segmentId: string | null = null,
) {
  return useQuery({
    queryKey: ['analytics', 'channels', campaignId ?? 'all', periodDays, segmentId ?? 'all'],
    queryFn: async () =>
      channelsFromApi(await analyticsApi.getChannels(campaignId, periodDays, segmentId)),
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

// ── A/B-эксперименты (фаза 16) ──────────────────────────────────────────────

export function useExperiments(enabled: boolean) {
  return useQuery({
    queryKey: abKeys.list,
    queryFn: abApi.list,
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
}

export function useExperimentResults(experimentId: string | null, enabled: boolean) {
  return useQuery({
    queryKey: abKeys.results(experimentId ?? ''),
    queryFn: () => abApi.getResults(experimentId as string),
    enabled: enabled && !!experimentId,
    retry: 0, // 409 «need ≥2 variants» и 404 не ретраим
    staleTime: 30_000,
  });
}

export function useExperimentOps() {
  const qc = useQueryClient();
  const invalidate = () => qc.invalidateQueries({ queryKey: abKeys.list });
  const create = useMutation({ mutationFn: abApi.create, onSuccess: invalidate });
  const setStatus = useMutation({
    mutationFn: ({ id, action }: { id: string; action: 'start' | 'stop' }) =>
      abApi.updateStatus(id, action),
    onSuccess: invalidate,
  });
  return { create, setStatus };
}

// ── Клиенты ─────────────────────────────────────────────────────────────────

export function useCustomerCard(number: string, enabled: boolean) {
  return useQuery({
    queryKey: customersKeys.card(number),
    queryFn: () => customersApi.card(number),
    enabled: enabled && number !== '',
    retry: (failures, error) => httpStatus(error) !== 404 && failures < 1,
    staleTime: 0,
    gcTime: 0, // личные данные: ушли со страницы — карточки в памяти нет
  });
}

export function useErasures(enabled: boolean) {
  return useQuery({
    queryKey: customersKeys.erasures,
    queryFn: customersApi.erasures,
    enabled,
    retry: 1,
    staleTime: 0,
    gcTime: 0,
  });
}

export function useErasureMutations() {
  const qc = useQueryClient();
  const onSettled = () => qc.invalidateQueries({ queryKey: customersKeys.all });
  return {
    request: useMutation({ mutationFn: customersApi.requestErasure, onSettled }),
    cancel: useMutation({ mutationFn: customersApi.cancelErasure, onSettled }),
  };
}

// ── Операции ────────────────────────────────────────────────────────────────

export function useOperations(enabled: boolean) {
  return useQuery({
    queryKey: operationsKeys.overview,
    queryFn: operationsApi.overview,
    enabled,
    retry: 1,
    staleTime: 0,
    // Пока действие ждёт исполнителя, его итог должен появиться сам.
    refetchInterval: q =>
      (q.state.data?.requests.some(r => r.status === 'PENDING') ? 3_000 : 60_000),
  });
}

export function useOperationRequest() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: operationsApi.request,
    // И после отказа: 409 значит, что список на экране устарел.
    onSettled: () => qc.invalidateQueries({ queryKey: operationsKeys.overview }),
  });
}

// ── Выплаты ─────────────────────────────────────────────────────────────────

export function usePayouts(enabled: boolean) {
  return useQuery({
    queryKey: payoutsKeys.overview,
    queryFn: payoutsApi.overview,
    enabled,
    retry: 1,
    staleTime: 0,
  });
}

export function usePayoutMutations() {
  const qc = useQueryClient();
  // И после отказа: 409 значит, что реестр на экране устарел.
  const onSettled = () => qc.invalidateQueries({ queryKey: payoutsKeys.overview });
  return {
    form: useMutation({ mutationFn: payoutsApi.form, onSettled }),
    confirm: useMutation({ mutationFn: payoutsApi.confirm, onSettled }),
    cancel: useMutation({ mutationFn: payoutsApi.cancel, onSettled }),
  };
}

// ── Журнал действий сотрудников ─────────────────────────────────────────────

export function useJournal(filter: JournalFilter, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: journalKeys.list(filter),
    queryFn: ({ pageParam }) => journalApi.page(filter, pageParam),
    initialPageParam: null as number | null,
    getNextPageParam: last => (last.more ? last.actions.at(-1)?.action_id : undefined),
    enabled,
    retry: 1,
    staleTime: 0,
    gcTime: 0, // вернулись на страницу — свежие действия, а не десять старых страниц
  });
}

// ── SSE realtime (фаза 19, аутентификация — этап B) ─────────────────────────

const SSE_URL = '/api/campaigns/events/stream';
const SSE_RETRY_BASE_MS = 1000;
const SSE_RETRY_MAX_MS = 30_000;

/** Короткоживущий (60 с) sse-токен: EventSource не умеет слать Authorization. */
async function fetchStreamToken(): Promise<string> {
  // silent: realtime опционален (fallback — refetchInterval), фоновые
  // переподключения не должны сыпать тостами.
  const { data } = await campaignClient.post<{ token: string; expires_in: number }>(
    '/events/token', null, { silent: true },
  );
  return data.token;
}

/**
 * Подписка на серверный поток начислений. На событие `stats` дебаунсит
 * инвалидацию кампаний и аналитики — KPI дашборда обновляются без перезагрузки.
 * Возвращает момент последнего события (для индикатора «обновлено N с»).
 *
 * Поток требует `?token=` (POST /events/token). Встроенный реконнект
 * EventSource повторил бы тот же URL с протухшим токеном (401 → CLOSED),
 * поэтому при ошибке соединение закрывается и открывается заново со свежим
 * токеном — с экспоненциальной паузой 1 → 30 с.
 */
export function useEventStream(enabled: boolean) {
  const qc = useQueryClient();
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!enabled || typeof EventSource === 'undefined') return;

    let es: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;
    let stopped = false;

    const scheduleReconnect = () => {
      if (stopped) return;
      const delay = Math.min(SSE_RETRY_MAX_MS, SSE_RETRY_BASE_MS * 2 ** attempt);
      attempt += 1;
      retryTimer = setTimeout(connect, delay);
    };

    async function connect() {
      retryTimer = null;
      let token: string;
      try {
        token = await fetchStreamToken();
      } catch (err) {
        // 401 — сессия завершена (интерцептор уже увёл на логин), 403 — нет
        // права dashboard: повтор не поможет. Остальное (сеть, 5xx) — повтор.
        const status = httpStatus(err);
        if (status !== 401 && status !== 403) scheduleReconnect();
        return;
      }
      if (stopped) return;
      es = new EventSource(`${SSE_URL}?token=${encodeURIComponent(token)}`);
      es.onopen = () => { attempt = 0; };
      es.onmessage = (evt) => {
        try {
          const data = JSON.parse(evt.data);
          if (data.type !== 'stats') return;
        } catch {
          return;
        }
        setLastEventAt(Date.now());
        if (debounceRef.current) clearTimeout(debounceRef.current);
        debounceRef.current = setTimeout(() => {
          // KPI-плитки, динамика и матрица — из /analytics/*, не из списка.
          qc.invalidateQueries({ queryKey: campaignKeys.all });
          qc.invalidateQueries({ queryKey: ['analytics'] });
        }, 800);
      };
      // Ошибку соединения не логируем в console: realtime опционален.
      es.onerror = () => {
        es?.close();
        es = null;
        scheduleReconnect();
      };
    }

    connect();

    return () => {
      stopped = true;
      es?.close();
      if (retryTimer) clearTimeout(retryTimer);
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [enabled, qc]);

  return { lastEventAt };
}

// ── ML-лимиты (фаза 18) ─────────────────────────────────────────────────────
type MlLimitsResponse = components['schemas']['MlLimitsResponse'];

const numify = (v: string | number) => (typeof v === 'number' ? v : parseFloat(v));

/** API → форма стейта страницы MlLimits ({bucket: {maxCashback, ...}}). */
function mlLimitsToUi(resp: MlLimitsResponse): { limits: UiMlLimits; globalEnabled: boolean } {
  const limits: UiMlLimits = {};
  for (const item of resp.limits || []) {
    limits[item.segment_bucket] = {
      maxCashback: numify(item.max_rate),
      minCashback: numify(item.min_rate),
      dailyBudget: numify(item.daily_budget),
      autoApprove: !!item.auto_approve,
      riskLevel: item.risk_level as UiMlLimits[string]['riskLevel'],
    };
  }
  return { limits, globalEnabled: !!resp.global_enabled };
}

/**
 * detail 503 у PUT /ml-limits (B39): лимиты записаны в БД, но снапшот для
 * serving-пути (правило R7) не опубликован — его переиздаст задача
 * планировщика. Другой 503 (шлюз, сервис лежит) — изменения НЕ записаны.
 */
export const ML_LIMITS_NOT_PUBLISHED =
  'saved but not published to the serving path; it will be retried';

function savedButNotPublished(err: unknown): boolean {
  const resp = (err as AxiosError<{ detail?: unknown }> | undefined)?.response;
  return resp?.status === 503 && resp.data?.detail === ML_LIMITS_NOT_PUBLISHED;
}

export function useMlLimits(enabled: boolean) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: ['ml-limits'],
    queryFn: async () => {
      const { data } = await campaignClient.get<MlLimitsResponse>('/ml-limits');
      return mlLimitsToUi(data);
    },
    enabled,
    retry: 1,
    staleTime: 30_000,
  });

  const save = useMutation({
    mutationFn: async ({ limits, globalEnabled }: {
      limits: UiMlLimits; globalEnabled: boolean;
    }) => {
      const payload = {
        global_enabled: globalEnabled,
        limits: Object.entries(limits).map(([bucket, l]) => ({
          segment_bucket: bucket,
          min_rate: String(l.minCashback),
          max_rate: String(l.maxCashback),
          daily_budget: String(l.dailyBudget),
          auto_approve: !!l.autoApprove,
          risk_level: l.riskLevel,
        })),
      };
      // published=false — сохранено, но ещё не действует (тост — на странице).
      try {
        await campaignClient.put('/ml-limits', payload, { silent: savedButNotPublished });
        return { published: true };
      } catch (err) {
        if (savedButNotPublished(err)) return { published: false };
        throw err;
      }
    },
    // В обоих исходах изменения уже в БД.
    onSuccess: () => qc.invalidateQueries({ queryKey: ['ml-limits'] }),
  });

  return { query, save };
}

// ── Пользователи админ-панели (фаза 15) ─────────────────────────────────────
type AdminUserPatch = Parameters<typeof authApi.updateUser>[1];

export interface UiAdminUser {
  id: string;
  name: string;
  email: string;
  role: Lowercase<AdminRole>;
  avatar: string;
  lastLogin: string;
  isActive: boolean;
  loginCodeSet: boolean;
}

function adminUserToUi(u: AdminUser): UiAdminUser {
  return {
    id: u.user_id,
    name: u.full_name,
    email: u.email,
    role: toUiRole(u.role),
    avatar: initialsOf(u.full_name),
    lastLogin: u.last_login_at
      ? new Date(u.last_login_at).toLocaleString('ru', {
          day: '2-digit', month: '2-digit', year: 'numeric',
          hour: '2-digit', minute: '2-digit',
        })
      : 'Ещё не входил',
    isActive: u.is_active,
    loginCodeSet: !!u.login_code_set,
  };
}

export function useAdminUsers(enabled: boolean) {
  const qc = useQueryClient();
  const query = useQuery<UiAdminUser[]>({
    queryKey: ['admin-users'],
    queryFn: async () => (await authApi.listUsers()).map(adminUserToUi),
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
  const invalidate = () => qc.invalidateQueries({ queryKey: ['admin-users'] });

  const create = useMutation({
    mutationFn: (p: { email: string; password: string; full_name: string; role: AdminRole }) =>
      authApi.createUser(p),
    onSuccess: invalidate,
  });
  const update = useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: AdminUserPatch }) =>
      authApi.updateUser(id, patch),
    onSuccess: invalidate,
  });
  const resetCode = useMutation({
    mutationFn: (id: string) => authApi.resetLoginCode(id),
    onSuccess: invalidate,
  });
  return { query, create, update, resetCode };
}

// ── Матрица прав ролей (фаза 26) ────────────────────────────────────────────
export function useRolePermissions(enabled: boolean) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: ['role-permissions'],
    queryFn: rolesApi.getPermissions,
    enabled,
    retry: 1,
    staleTime: 30_000,
  });
  const update = useMutation({
    mutationFn: ({ role, permissions }: { role: AdminRole; permissions: Record<string, boolean> }) =>
      rolesApi.updatePermissions(role, permissions),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['role-permissions'] }),
  });
  return { query, update };
}

// ── SHAP-объяснение по клиенту ──────────────────────────────────────────────
// Через campaign_manager /ml/explain — без побочных эффектов serving-пути (B27).
export function useLiveExplanation(userId: string | null, enabled: boolean) {
  return useQuery<{ explanation: UiExplanation | null; userId: string }>({
    queryKey: ['explanation', userId],
    queryFn: async () => {
      const data = await recommendationsApi.explain(userId as string, 5);
      return { explanation: explanationFromApi(data), userId: userId as string };
    },
    enabled: enabled && !!userId,
    retry: 0,
    staleTime: 60_000,
  });
}

// ── Ростер клиентов с prediction для левой панели (фаза 25) ──────────────────
export function useMlCustomers(enabled: boolean) {
  return useQuery({
    queryKey: ['ml', 'customers'],
    queryFn: async () => {
      const { data } = await campaignClient.get<MlCustomer[]>('/ml/customers', {
        params: { limit: 20 },
      });
      return mlCustomersFromApi(data);
    },
    enabled,
    retry: 1,
    staleTime: 60_000,
  });
}
