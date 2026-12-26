/** Страница «Журнал»: обёртка над `/journal` в campaign_manager. */
import { campaignClient } from '@/shared/api/client';
import type { components, operations } from '@/shared/api/generated/campaign-manager';

type Schemas = components['schemas'];

export type StaffJournal = Schemas['StaffJournal'];
export type StaffAction = Schemas['StaffActionItem'];
export type StaffChange = Schemas['StaffChange'];
type Query = NonNullable<operations['staff_journal_journal_get']['parameters']['query']>;
export type JournalGroup = NonNullable<Query['group']>;

export interface JournalFilter { group: JournalGroup | null; search: string }

export const journalApi = {
  /** `before` — последнее показанное действие: дальше идут более ранние. */
  page: async ({ group, search }: JournalFilter, before: number | null): Promise<StaffJournal> => {
    const { data } = await campaignClient.get<StaffJournal>('/journal', {
      params: { group: group ?? undefined, search: search || undefined, before: before ?? undefined },
    });
    return data;
  },
};

export const journalKeys = {
  list: (filter: JournalFilter) => ['journal', filter.group, filter.search] as const,
};
