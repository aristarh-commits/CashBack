/** Страница «Клиенты»: обёртка над `/customers/*` в campaign_manager. */
import { campaignClient, httpStatus } from '@/shared/api/client';
import type { components } from '@/shared/api/generated/campaign-manager';

type Schemas = components['schemas'];

export type CustomerCard = Schemas['CustomerCard'];
export type CustomerAccrual = Schemas['CustomerAccrual'];
export type CustomerRefusal = Schemas['CustomerRefusal'];
export type CustomerOffer = Schemas['CustomerOffer'];
export type CustomerCampaign = Schemas['CustomerCampaign'];
export type CustomerErasure = Schemas['CustomerErasure'];

export const customersApi = {
  // 404 — такого клиента нет: страница скажет об этом сама.
  card: async (number: string): Promise<CustomerCard> => {
    const { data } = await campaignClient.get<CustomerCard>('/customers/card', {
      params: { number }, silent: error => httpStatus(error) === 404,
    });
    return data;
  },
  // Обезличивание — только ADMIN.
  erasures: async (): Promise<CustomerErasure[]> =>
    (await campaignClient.get<CustomerErasure[]>('/customers/erasures')).data,
  requestErasure: async (
    { userId, ...body }: { userId: string } & Schemas['CustomerErasureCreate'],
  ): Promise<CustomerErasure> =>
    (await campaignClient.post<CustomerErasure>(`/customers/${userId}/erasure`, body)).data,
  cancelErasure: async (userId: string): Promise<void> => {
    await campaignClient.delete(`/customers/${userId}/erasure`);
  },
};

export const customersKeys = {
  all: ['customers'] as const,
  card: (number: string) => ['customers', 'card', number] as const,
  erasures: ['customers', 'erasures'] as const,
};
