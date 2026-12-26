/** Страница «Клиенты»: обёртка над `/customers/card` в campaign_manager. */
import { campaignClient, httpStatus } from '@/shared/api/client';
import type { components } from '@/shared/api/generated/campaign-manager';

type Schemas = components['schemas'];

export type CustomerCard = Schemas['CustomerCard'];
export type CustomerAccrual = Schemas['CustomerAccrual'];
export type CustomerRefusal = Schemas['CustomerRefusal'];
export type CustomerOffer = Schemas['CustomerOffer'];
export type CustomerCampaign = Schemas['CustomerCampaign'];

export const customersApi = {
  // 404 — такого клиента нет: страница скажет об этом сама.
  card: async (number: string): Promise<CustomerCard> => {
    const { data } = await campaignClient.get<CustomerCard>('/customers/card', {
      params: { number }, silent: error => httpStatus(error) === 404,
    });
    return data;
  },
};

export const customersKeys = { card: (number: string) => ['customers', number] as const };
