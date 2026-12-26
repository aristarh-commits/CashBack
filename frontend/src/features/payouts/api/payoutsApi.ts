/** Страница «Выплаты»: обёртка над `/payouts` в campaign_manager. */
import type { AxiosError } from 'axios';
import { campaignClient, httpStatus } from '@/shared/api/client';
import type { components } from '@/shared/api/generated/campaign-manager';

type Schemas = components['schemas'];

export type PayoutsOverview = Schemas['PayoutsOverview'];
export type PayoutRegister = Schemas['PayoutRegister'];

// Реестр за месяц — это все клиенты сразу: обычных 8 секунд может не хватить.
const timeout = 60_000;
// 409 — реестр уже сформировал или закрыл другой сотрудник: страница скажет сама.
const silent = (error: unknown) => httpStatus(error) === 409;

export const payoutsApi = {
  overview: async (): Promise<PayoutsOverview> => {
    const { data } = await campaignClient.get<PayoutsOverview>('/payouts', { timeout });
    return data;
  },

  form: async (): Promise<PayoutRegister> => {
    const { data } = await campaignClient.post<PayoutRegister>('/payouts/registers', null, { timeout, silent });
    return data;
  },

  file: async (id: number): Promise<Blob> => {
    const { data } = await campaignClient.get<Blob>(
      `/payouts/registers/${id}/file`, { timeout, responseType: 'blob' },
    );
    return data;
  },

  // 422 — номеров нет в файле: окно покажет, каких.
  confirm: async ({ id, refused }: { id: number; refused: string[] }): Promise<PayoutRegister> => {
    const { data } = await campaignClient.post<PayoutRegister>(
      `/payouts/registers/${id}/confirm`, { refused },
      { timeout, silent: error => silent(error) || httpStatus(error) === 422 },
    );
    return data;
  },

  cancel: async (id: number): Promise<PayoutRegister> => {
    const { data } = await campaignClient.post<PayoutRegister>(
      `/payouts/registers/${id}/cancel`, null, { timeout, silent },
    );
    return data;
  },
};

/** Номера, которых нет в файле реестра, — из ответа 422 на подтверждение. */
export function notInFile(error: unknown): { customers: string[]; total: number } | null {
  if (httpStatus(error) !== 422) return null;
  const { detail } = (error as AxiosError<{ detail?: unknown }>).response!.data;
  return detail && typeof detail === 'object' && 'customers' in detail
    ? detail as { customers: string[]; total: number } : null;
}

export const payoutsKeys = { overview: ['payouts'] as const };
