/**
 * Вызовы mobile_api. Типы — из его OpenAPI (`make gen-api-types`).
 *
 * База — `/api/mobile` того же домена: nginx и Ingress срезают префикс.
 */
import type { components } from "@/shared/api/generated/mobile-api";
import type { Session } from "./session";

type Schemas = components["schemas"];
export type Offer = Schemas["CustomerOffer"];
export type Offers = Schemas["CustomerOffersResponse"];
export type Balance = Schemas["CashbackBalance"];
export type HistoryItem = Schemas["CashbackHistoryItem"];
export type Refusal = Schemas["CashbackRefusal"];
export type CashbackHistory = Schemas["CashbackHistoryResponse"];
export type Category = Schemas["CashbackCategory"];
export type Answer = Schemas["RespondAction"];
export type AnswerResult = Schemas["RespondResponse"];
export type PayoutMessage = Schemas["PayoutNotification"];
export type RefundMessage = Schemas["RefundNotification"];
export type DemoCustomer = Schemas["DemoCustomer"];

const BASE = "/api/mobile";
const TIMEOUT_MS = 10_000;

/** Отказ сервиса; `status` 0 — ответа не было вовсе. */
export class ApiError extends Error {
  constructor(readonly status: number, readonly detail: string) {
    super(detail || `HTTP ${status}`);
  }
}

async function request<T>(path: string, token?: string, init: RequestInit = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(BASE + path, {
      ...init,
      signal: AbortSignal.timeout(TIMEOUT_MS),
      headers: {
        ...(init.body ? { "Content-Type": "application/json" } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
    });
  } catch {
    throw new ApiError(0, "");
  }
  if (!response.ok) {
    const body = (await response.json().catch(() => null)) as { detail?: unknown } | null;
    throw new ApiError(response.status, typeof body?.detail === "string" ? body.detail : "");
  }
  return (response.status === 204 ? undefined : await response.json()) as T;
}

const own = (path: string, { userId, token }: Session, init?: RequestInit) =>
  [`/v1/mobile/${path}/${userId}`, token, init] as const;

/**
 * Подобрать новые предложения. Возвращает id в порядке, в котором их стоит
 * показать; сами предложения — в `getOffers`. Каждый вызов расходует дневной
 * предел показов, поэтому он один на открытие страницы.
 */
export async function pickNewOffers(session: Session): Promise<string[]> {
  const data = await request<Schemas["MobileRecommendationsResponse"]>(
    ...own("recommendations", session));
  return data.recommendations.flatMap(r => r.recommendation_id ?? []);
}

export const getOffers = (session: Session) => request<Offers>(...own("offers", session));

export const getBalance = (session: Session) =>
  request<Balance>(...own("cashback/balance", session));

export const HISTORY_DAYS = 90;

export function getHistory(session: Session): Promise<CashbackHistory> {
  const from = new Date(Date.now() - HISTORY_DAYS * 86_400_000).toISOString();
  const [path, token] = own("cashback/history", session);
  return request(`${path}?period_from=${encodeURIComponent(from)}`, token);
}

/** Сообщения о выплатах и возвратах (предложения — на своей вкладке). */
export async function getMessages(session: Session): Promise<(PayoutMessage | RefundMessage)[]> {
  const data = await request<Schemas["MobileNotificationsResponse"]>(
    ...own("notifications", session));
  return data.notifications.filter(n => n.type !== "offer");
}

export async function getCategories(session: Session): Promise<Category[]> {
  const data = await request<Schemas["CashbackCategoriesResponse"]>(
    ...own("categories", session));
  return data.categories;
}

export const setCategoryExcluded = (session: Session, mcc: string, excluded: boolean) =>
  request<void>(`/v1/mobile/categories/${session.userId}/excluded/${mcc}`, session.token,
    { method: excluded ? "PUT" : "DELETE" });

export const respond = (session: Session, offerId: string, action: Answer) =>
  request<AnswerResult>(`/v1/mobile/recommendations/${offerId}/respond`, session.token,
    { method: "POST", body: JSON.stringify({ action }) });

// ── Вход для показа системы: 404, если он выключен (DEMO_LOGIN) ──────────────
export async function getDemoCustomers(): Promise<DemoCustomer[]> {
  return (await request<Schemas["DemoCustomersResponse"]>("/v1/demo/customers")).customers;
}

export async function demoLogin(externalId: string): Promise<string> {
  const data = await request<Schemas["DemoLoginResponse"]>("/v1/demo/login", undefined,
    { method: "POST", body: JSON.stringify({ external_id: externalId }) });
  return data.access_token;
}
