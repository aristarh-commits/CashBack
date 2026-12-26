/**
 * Модель данных страниц админки: типы, общие для демо- и live-режима, и
 * справочники (сегменты, категории MCC), которые App отдаёт через контекст.
 */
import { createContext, useContext } from 'react';

import { MCC_CATEGORIES, SEGMENTS, type UserRecord } from '@/data/mockData';
import type { CampaignForm, UiCampaign, UiChange, UiChangeRequest, UiMlLimits } from '@/shared/api/adapters';
import type { PanelState } from '@/shared/api/live';

export type Role = UserRecord['role'];
export type Permissions = Record<string, boolean>;
export type PermissionsMatrix = Record<Role, Permissions>;
export type Period = '7d' | '30d' | '90d';

export const PERIOD_DAYS: Record<Period, number> = { '7d': 7, '30d': 30, '90d': 90 };

/** Пользователь админки в списке: id — число в демо, UUID в live. */
export interface UiUser {
  id: string | number;
  name: string;
  email: string;
  role: Role;
  avatar: string;
  lastLogin: string;
  isActive?: boolean;
  /** Настроен одноразовый код входа (только live). */
  loginCodeSet?: boolean;
}

/** Текущий пользователь; права — из /auth/me (live) или из матрицы демо. */
export interface CurrentUser extends UiUser {
  perms: Permissions;
}

export interface SegmentOption { id: string; name: string; count: number }
export interface MccOption { code: string; name: string; icon: string }

export interface ToastMessage {
  msg: string;
  type: 'success' | 'error' | 'warning' | 'info';
}

/** Решение по запросу изменить запущенную кампанию. */
export type ChangeDecision =
  { kind: 'approve' } | { kind: 'withdraw' } | { kind: 'reject'; reason: string };

/** Операции страницы «Кампании»: live — API, демо — локальный стейт. */
export interface CampaignOps {
  isLive: boolean;
  /** Сохраняет черновик; `submit` — и отправляет его на запуск. */
  save: (data: CampaignForm, isEdit: boolean, submit: boolean) => Promise<{
    saved: boolean; submitFailed?: boolean;
  }>;
  submit: (id: UiCampaign['id']) => Promise<boolean>;
  /** Запуск чужого черновика — того, что на экране. */
  approve: (campaign: UiCampaign) => Promise<{ changed: boolean; startsInFuture?: boolean }>;
  sendBack: (campaign: UiCampaign, reason: string) => Promise<boolean>;
  /** Пополнить бюджет или продлить запущенную кампанию. */
  requestChange: (campaign: UiCampaign, change: UiChangeRequest) => Promise<boolean>;
  decideChange: (campaign: UiCampaign, change: UiChange, decision: ChangeDecision) => Promise<boolean>;
  changeStatus: (id: UiCampaign['id'], newStatus: UiCampaign['status']) => Promise<{
    changed: boolean; startsInFuture?: boolean;
  }>;
  remove: (id: UiCampaign['id']) => Promise<boolean>;
  archive: (id: UiCampaign['id']) => Promise<boolean>;
  showArchived: boolean;
  setShowArchived: (show: boolean) => void;
}

/** Форма пользователя: id есть у существующего, password — у нового в live. */
export interface UserForm {
  id?: UiUser['id'];
  name: string;
  email: string;
  role: Role;
  avatar?: string;
  password?: string;
}

/** Операции страницы «Пользователи» в live-режиме. */
export interface LiveUsersOps {
  enabled: boolean;
  users: UiUser[];
  loading: boolean;
  save: (data: UserForm, isEdit: boolean) => Promise<boolean>;
  changeRole: (id: UiUser['id'], role: Role) => Promise<boolean>;
  deactivate: (id: UiUser['id']) => Promise<boolean>;
  resetCode: (id: UiUser['id']) => Promise<boolean>;
  perms: {
    matrix: PermissionsMatrix | null;
    toggle: (role: Role, key: string, next: boolean) => Promise<boolean>;
  };
}

export interface LiveMlLimits {
  /** До ответа GET /ml-limits формы нет: сохранять ещё нечего. */
  state: PanelState;
  retry: () => void;
  initial: { limits: UiMlLimits; globalEnabled: boolean } | null;
  save: (limits: UiMlLimits, globalEnabled: boolean) => Promise<{
    saved: boolean; published?: boolean;
  }>;
}

export interface ReferenceData {
  segments: SegmentOption[];
  mccCategories: MccOption[];
}

export const ReferenceContext = createContext<ReferenceData>({
  segments: SEGMENTS, mccCategories: MCC_CATEGORIES,
});

/** Справочники (фаза 21): live — из API, иначе mock. */
export const useReferenceData = (): ReferenceData => useContext(ReferenceContext);
