/**
 * Campaign Manager — typed wrappers around `/campaigns/*`.
 */
import { campaignClient } from '@/shared/api/client';
import type {
  AudienceEstimate, AudienceFilters, Campaign, CampaignCreatePayload, CampaignStats,
  CampaignSummary, StatusActionResponse, ApplicableCampaign,
} from '@/shared/api/types';

export const campaignApi = {
  list: async (): Promise<CampaignSummary[]> => {
    const { data } = await campaignClient.get<CampaignSummary[]>('/campaigns/active');
    return data;
  },

  /** Full list for the admin UI — any status, newest first; archived
   *  campaigns (B24) only with `includeArchived`. */
  listAll: async (status?: string, limit = 200, includeArchived = false): Promise<Campaign[]> => {
    const { data } = await campaignClient.get<Campaign[]>('/campaigns', {
      params: {
        ...(status ? { status } : {}),
        limit,
        ...(includeArchived ? { include_archived: true } : {}),
      },
    });
    return data;
  },

  /** Field edit — backend allows this only while the campaign is DRAFT. */
  update: async (id: string, payload: Partial<CampaignCreatePayload>): Promise<Campaign> => {
    const { data } = await campaignClient.patch<Campaign>(`/campaigns/${id}`, payload);
    return data;
  },

  create: async (payload: CampaignCreatePayload): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>('/campaigns', payload);
    return data;
  },

  /** Удаление — только черновик без истории (право campaigns_delete);
   *  кампанию с историей бэкенд отклонит 409 (B24). */
  remove: async (id: string): Promise<void> => {
    await campaignClient.delete(`/campaigns/${id}`);
  },

  /** Архив PAUSED/COMPLETED-кампании (B24): история остаётся, кампания
   *  скрыта из списков и больше никому не положена. */
  archive: async (id: string): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(`/campaigns/${id}/archive`);
    return data;
  },

  /** Черновик — на запуск. Подтверждает другой сотрудник: `approve`. */
  submit: async (id: string): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(`/campaigns/${id}/submit`);
    return data;
  },

  /** `submittedAt` — отправка, которую видел сотрудник: если черновик с тех
   *  пор изменили, сервер ответит 409. */
  approve: async (id: string, submittedAt: string): Promise<StatusActionResponse> => {
    const { data } = await campaignClient.post<StatusActionResponse>(
      `/campaigns/${id}/approve`, { submitted_at: submittedAt },
    );
    return data;
  },

  sendBack: async (id: string, submittedAt: string, reason: string): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(
      `/campaigns/${id}/return`, { submitted_at: submittedAt, reason },
    );
    return data;
  },

  /** Больше бюджета и/или позже конец. Подтверждает другой сотрудник. */
  requestChange: async (
    id: string, change: { budget_total?: string; end_date?: string },
  ): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(`/campaigns/${id}/changes`, change);
    return data;
  },

  approveChange: async (id: string, changeId: string): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(
      `/campaigns/${id}/changes/${changeId}/approve`);
    return data;
  },

  rejectChange: async (id: string, changeId: string, reason: string): Promise<Campaign> => {
    const { data } = await campaignClient.post<Campaign>(
      `/campaigns/${id}/changes/${changeId}/reject`, { reason });
    return data;
  },

  withdrawChange: async (id: string, changeId: string): Promise<Campaign> => {
    const { data } = await campaignClient.delete<Campaign>(`/campaigns/${id}/changes/${changeId}`);
    return data;
  },

  get: async (id: string): Promise<Campaign> => {
    const { data } = await campaignClient.get<Campaign>(`/campaigns/${id}`);
    return data;
  },

  updateStatus: async (
    id: string,
    action: 'activate' | 'pause' | 'complete',
  ): Promise<StatusActionResponse> => {
    const { data } = await campaignClient.patch<StatusActionResponse>(
      `/campaigns/${id}/status`,
      null,
      { params: { action } },
    );
    return data;
  },

  estimateAudience: async (
    filters: AudienceFilters, signal?: AbortSignal,
  ): Promise<AudienceEstimate> => {
    const params = new URLSearchParams();
    for (const id of filters.segment_ids) params.append('segment_ids', String(id));
    for (const code of filters.mcc_codes) params.append('mcc_codes', code);
    if (filters.rfm_min != null) params.set('rfm_min', String(filters.rfm_min));
    if (filters.rfm_max != null) params.set('rfm_max', String(filters.rfm_max));
    if (filters.control_share > 0) params.set('control_share', String(filters.control_share));
    const { data } = await campaignClient.get<AudienceEstimate>(
      '/campaigns/audience/estimate',
      { params, signal },
    );
    return data;
  },

  getStats: async (id: string): Promise<CampaignStats> => {
    const { data } = await campaignClient.get<CampaignStats>(`/campaigns/${id}/stats`);
    return data;
  },

  applicable: async (userId: string, limit = 20): Promise<ApplicableCampaign[]> => {
    const { data } = await campaignClient.get<ApplicableCampaign[]>(
      `/campaigns/applicable/${userId}`,
      { params: { limit } },
    );
    return data;
  },
};

export const campaignKeys = {
  all:        ['campaigns'] as const,
  list:       (includeArchived: boolean) => ['campaigns', 'list', { includeArchived }] as const,
  active:     ['campaigns', 'active'] as const,
  detail:     (id: string)    => ['campaigns', 'detail', id] as const,
  stats:      (id: string)    => ['campaigns', 'stats', id]  as const,
  audience:   (filters: AudienceFilters) => ['campaigns', 'audience', filters] as const,
};
