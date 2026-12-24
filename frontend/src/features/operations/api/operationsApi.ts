/** Страница «Операции»: обёртки над `/operations` в campaign_manager. */
import { campaignClient, httpStatus } from '@/shared/api/client';
import type { components } from '@/shared/api/generated/campaign-manager';

type Schemas = components['schemas'];

export type OperationsOverview = Schemas['OperationsOverview'];
export type NightlyJob = Schemas['NightlyJob'];
export type UnpaidFinding = Schemas['UnpaidFinding'];
export type DeadLetter = Schemas['DeadLetter'];
export type QuarantineFile = Schemas['QuarantineFile'];
export type RefundDebt = Schemas['RefundDebt'];
export type OperationRequest = Schemas['OperationRequest'];
export type OperationRequestCreate = Schemas['OperationRequestCreate'];
export type OperationRequestsCreated = Schemas['OperationRequestsCreated'];

export const operationsApi = {
  overview: async (): Promise<OperationsOverview> => {
    const { data } = await campaignClient.get<OperationsOverview>('/operations');
    return data;
  },

  // 409 — всё уже разобрали: страница скажет об этом сама.
  request: async (body: OperationRequestCreate): Promise<OperationRequestsCreated> => {
    const { data } = await campaignClient.post<OperationRequestsCreated>(
      '/operations/requests', body, { silent: error => httpStatus(error) === 409 },
    );
    return data;
  },
};

export const operationsKeys = { overview: ['operations'] as const };
