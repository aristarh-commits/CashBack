import React, { useState, useEffect, useMemo } from "react";
import { QueryClient, QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import { Toaster, toast } from "sonner";

import {
  ReferenceContext, type CampaignOps, type ChangeDecision, type CurrentUser,
  type LiveMlLimits, type LiveUsersOps, type Permissions, type Role,
} from "./shared/model";
import type { CampaignForm, UiCampaign, UiChange, UiChangeRequest } from "./shared/api/adapters";
import { AppShell } from "./components/cashback/Layout";
import { LiveStatus } from "./components/cashback/UI";
import Dashboard from "./components/cashback/pages/Dashboard";
import Campaigns from "./components/cashback/pages/Campaigns";
import Analytics from "./components/cashback/pages/Analytics";
import Experiments from "./components/cashback/pages/Experiments";
import Customers from "./components/cashback/pages/Customers";
import Operations from "./components/cashback/pages/Operations";
import Journal from "./components/cashback/pages/Journal";
import Payouts from "./components/cashback/pages/Payouts";
import Explanations from "./components/cashback/pages/Explanations";
import MlLimits from "./components/cashback/pages/MlLimits";
import Users from "./components/cashback/pages/Users";
import Login from "./components/cashback/pages/Login";
import ChangePassword from "./components/cashback/pages/ChangePassword";
import LoginCode from "./components/cashback/pages/LoginCode";

import {
  USERS, CAMPAIGNS as INITIAL_CAMPAIGNS, PERMISSIONS,
  SEGMENTS as MOCK_SEGMENTS, MCC_CATEGORIES as MOCK_MCC, type UserRecord,
} from "./data/mockData";
import {
  useApiHealth, useLiveCampaigns, useCampaignOps, statusToAction, useAdminUsers,
  panelState, useMlLimits, useEventStream, useReference, useRolePermissions,
} from "./shared/api/live";
import { authApi, toUiRole, initialsOf, type AdminRole, type AdminUser } from "./features/auth/api/authApi";
import {
  isAuthenticated, onAuthChange, onLoginCodeSetupRequired, onPasswordChangeRequired,
} from "./shared/api/tokenStore";

// ── Error Boundary ─────────────────────────────────────────────────────────────
class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { hasError: boolean }
> {
  state = { hasError: false };
  static getDerivedStateFromError() { return { hasError: true }; }
  componentDidCatch(error: Error) {
    console.log(`ErrorBoundary caught:`, error);
    toast.error(`Что-то пошло не так, обновите страницу`);
  }
  render() {
    return this.state.hasError
      ? <div style={{ padding: 32, textAlign: "center", color: "#94a3b8" }}>Произошла ошибка</div>
      : this.props.children;
  }
}

// ── Page titles ────────────────────────────────────────────────────────────────
const PAGE_TITLES: Record<string, { title: string; subtitle: string }> = {
  dashboard:    { title: "Дашборд",              subtitle: "Обзор состояния платформы" },
  campaigns:    { title: "Управление кампаниями", subtitle: "Создание и мониторинг кэшбэк-программ" },
  analytics:    { title: "Аналитика",            subtitle: "Интерактивные отчёты и воронки" },
  experiments:  { title: "A/B-эксперименты",     subtitle: "Двухпропорционный z-тест: control vs treatment" },
  explanations: { title: "ML-объяснения",        subtitle: "SHAP-разбор рекомендаций для каждого клиента" },
  ml_limits:    { title: "ML-лимиты",            subtitle: "Максимальные ставки кэшбэка для ML-рекомендаций по сегментам" },
  customers:    { title: "Клиенты",              subtitle: "Почему клиенту не пришёл кэшбэк" },
  payouts:      { title: "Выплаты",              subtitle: "Реестры для банка и подтверждение зачислений" },
  operations:   { title: "Операции",             subtitle: "Покупки, которые ждут решения, и ночные задачи" },
  users:        { title: "Пользователи",         subtitle: "Управление доступом и ролями" },
  journal:      { title: "Журнал",               subtitle: "Кто из сотрудников что сделал" },
};

// ── Live/demo indicator (TopBar action slot) ───────────────────────────────────
function DataSourceBadge({ live }: { live: boolean }) {
  return (
    <div title={live
      ? "Данные загружаются из backend-сервисов (docker-стек запущен)"
      : "Backend недоступен — интерфейс работает на демо-данных"}
      style={{
        display: "flex", alignItems: "center", gap: 6,
        padding: "4px 10px", borderRadius: 20, fontSize: 11, fontWeight: 700,
        background: live ? "oklch(0.95 0.05 160)" : "#fef9c3",
        color: live ? "oklch(0.40 0.15 160)" : "#92400e",
        border: `1px solid ${live ? "oklch(0.85 0.08 160)" : "#fde68a"}`,
        whiteSpace: "nowrap", userSelect: "none",
      }}>
      <span style={{
        width: 7, height: 7, borderRadius: "50%",
        background: live ? "oklch(0.65 0.18 160)" : "#eab308",
      }} />
      {live ? "LIVE API" : "ДЕМО-ДАННЫЕ"}
    </div>
  );
}

// ── Realtime indicator (фаза 19) ────────────────────────────────────────────────
function RealtimeIndicator({ lastEventAt }: { lastEventAt: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const secs = Math.max(0, Math.round((now - lastEventAt) / 1000));
  return (
    <div title="Realtime-поток начислений (SSE)" style={{
      display: "flex", alignItems: "center", gap: 6,
      fontSize: 11, color: "#64748b", whiteSpace: "nowrap",
    }}>
      <span style={{
        width: 7, height: 7, borderRadius: "50%",
        background: "oklch(0.65 0.18 160)",
        boxShadow: secs < 3 ? "0 0 0 3px oklch(0.90 0.10 160)" : "none",
        transition: "box-shadow 0.3s",
      }} />
      обновлено {secs} с назад
    </div>
  );
}

// Одна и та же ссылка, пока список кампаний грузится: страницы мемоизируют
// расчёты по списку, новый [] на каждый рендер сбрасывал бы их.
const NO_CAMPAIGNS: UiCampaign[] = [];

const toAdminRole = (role: string) => role.toUpperCase() as AdminRole;

/** Право, без которого страница недоступна (ML-лимиты — см. NAV_ITEMS). */
const PAGE_PERMS: Record<string, string> = {
  dashboard: "dashboard",
  campaigns: "campaigns_view",
  analytics: "analytics",
  experiments: "analytics",
  explanations: "analytics",
  ml_limits: "users",
  customers: "customers",
  payouts: "payouts",
  users: "users",
};

/** Страницы роли ADMIN: права на них из матрицы нет. */
const ADMIN_PAGES = ["operations", "journal"];
const canOpen = (page: string, role: Role): boolean =>
  ADMIN_PAGES.includes(page) ? role === "admin" : PERMISSIONS[role][PAGE_PERMS[page]];

/** Куда попадает после входа тот, кому закрыт дашборд (поддержка). */
const firstPage = (perms: Permissions): string =>
  Object.keys(PAGE_PERMS).find(page => perms[PAGE_PERMS[page]]) ?? "dashboard";

// Демо-режим: тот же признак, что starts_in_future бэкенда — старт (полночь
// UTC дня startDate) ещё не наступил.
function startsInFuture(c: { startDate?: string }): boolean {
  return !!c.startDate && c.startDate > new Date().toISOString().slice(0, 10);
}

// ── Layout ─────────────────────────────────────────────────────────────────────
function AppContent() {
  const [chosenPage, setPage] = useState("dashboard");
  const [demoUser, setDemoUser] = useState<UserRecord>(USERS[0]);
  const [localCampaigns, setLocalCampaigns] = useState<UiCampaign[]>(INITIAL_CAMPAIGNS);
  // «Показать архив» на странице кампаний (B24): в live — include_archived=true.
  const [showArchived, setShowArchived] = useState(false);

  // ── Auth (фаза 15, этап B): live-режим требует JWT-сессию ─────────────────
  const [authUser, setAuthUser] = useState<AdminUser | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  // 403 «password change required» с любого эндпоинта (этап B).
  const [pwdChangeForced, setPwdChangeForced] = useState(false);
  // То же для «one-time code setup required»: код сбросили или сделали обязательным.
  const [codeSetupForced, setCodeSetupForced] = useState(false);
  const qc = useQueryClient();

  const health = useApiHealth();

  // Восстановление сессии по refresh-токену при первом онлайне API.
  useEffect(() => {
    if (!health.campaigns || authChecked) return;
    (async () => {
      try {
        setAuthUser(await authApi.restoreSession());
      } catch { /* refresh протух — остаёмся на странице логина */ }
      setAuthChecked(true);
    })();
  }, [health.campaigns, authChecked]);

  // Сессия завершена (logout / refresh отклонён) → мгновенный logout в UI;
  // кэш прошлой сессии не должен достаться следующему пользователю
  // (health-пинг оставляем — иначе UI мигнёт в демо-режим).
  useEffect(() => onAuthChange(() => {
    if (isAuthenticated()) return;
    setAuthUser(null);
    setPwdChangeForced(false);
    setCodeSetupForced(false);
    qc.removeQueries({ predicate: q => q.queryKey[0] !== "api-health" });
  }), [qc]);

  useEffect(() => onPasswordChangeRequired(() => setPwdChangeForced(true)), []);
  useEffect(() => onLoginCodeSetupRequired(() => setCodeSetupForced(true)), []);

  async function handleLogin(email: string, password: string, code?: string) {
    await authApi.login(email, password, code);
    setAuthUser(await authApi.me());    // доступен и до смены пароля, и до настройки кода
  }

  /** Пароль сменён или код настроен: токены уже новые. */
  async function handleAccountReady() {
    setAuthUser(await authApi.me());
    setPwdChangeForced(false);
    setCodeSetupForced(false);
    // Ответы, полученные с 403 «… required» (часть хуков гасит ошибку в
    // пустой список), не должны дожить до staleTime.
    qc.invalidateQueries({ predicate: q => q.queryKey[0] !== "api-health" });
  }

  async function handleLogout() {
    await authApi.logout();             // POST /auth/logout, затем clearTokens
    setPage("dashboard");
  }

  const authed = authUser != null;
  const mustChangePassword = authed && (!!authUser.must_change_password || pwdChangeForced);
  const mustSetLoginCode = authed && (!!authUser.must_set_login_code || codeSetupForced);
  // Запросы к API — только с полноценной сессией: до смены пароля и настройки
  // кода сервер принимает токен лишь на сами эти действия и на /auth/me.
  const session = health.campaigns && authed && !mustChangePassword && !mustSetLoginCode;
  const livePerms: Permissions = authUser?.permissions ?? {};
  const canManageUsers = session && !!livePerms.users;
  const liveQ = useLiveCampaigns(session && !!livePerms.campaigns_view, showArchived);
  const ops = useCampaignOps();
  const adminUsers = useAdminUsers(canManageUsers);
  const mlLimits = useMlLimits(session && !!livePerms.analytics);
  const rolePerms = useRolePermissions(canManageUsers);

  // Live — это полноценная сессия, а не «список кампаний пришёл» (B50): при
  // ошибке или загрузке списка UI остаётся в live с пустым списком и явной
  // ошибкой, а не подменяет данные банка демо-кампаниями.
  const isLive = session;
  const listedCampaigns = isLive ? (liveQ.data ?? NO_CAMPAIGNS) : localCampaigns;
  // Архивные кампании видны только на странице кампаний под «Показать архив»;
  // дашборд, аналитика и счётчик в сайдбаре их не учитывают. useMemo — та же
  // ссылка между рендерами (страницы мемоизируют расчёты по списку).
  const campaigns = useMemo(
    () => listedCampaigns.filter(c => !c.archivedAt), [listedCampaigns]);

  // Справочники (фаза 21): в live — из API, иначе mock. Единый источник для
  // визарда кампаний, фильтров аналитики и карточек ML-лимитов.
  const reference = useReference(isLive);
  const segments = reference.segments ?? MOCK_SEGMENTS;
  const mccCategories = reference.mccCategories ?? MOCK_MCC;
  const referenceData = useMemo(
    () => ({ segments, mccCategories }), [segments, mccCategories]);

  // Realtime-поток начислений (фаза 19): при работающем стеке KPI обновляются
  // без перезагрузки, как только транзакция прошла через listener.
  const { lastEventAt } = useEventStream(isLive && !!livePerms.dashboard);

  // В live-режиме текущий пользователь — из /auth/me, роль управляет UI.
  // Права — оттуда же (фаза 26), в демо — из матрицы роли.
  const currentUser: CurrentUser = health.campaigns && authed
    ? {
        id: authUser.user_id,
        name: authUser.full_name,
        email: authUser.email,
        role: toUiRole(authUser.role),
        avatar: initialsOf(authUser.full_name),
        lastLogin: authUser.last_login_at
          ? new Date(authUser.last_login_at).toLocaleString("ru")
          : "—",
        perms: authUser.permissions ?? PERMISSIONS[toUiRole(authUser.role)],
      }
    : { ...demoUser, perms: PERMISSIONS[demoUser.role] };

  // ── Мутации кампаний: live → API + refetch, demo → локальный стейт ───────────
  // Черновик запускают вдвоём: один отправляет, другой подтверждает. Демо
  // повторяет это правило — «другого» выбирают в меню пользователя.
  const demoSubmission = () => ({
    submittedBy: demoUser.id, submittedByName: demoUser.name,
    submittedAt: new Date().toISOString(), returnReason: null,
  });
  const patchDemo = (id: UiCampaign["id"], change: (c: UiCampaign) => Partial<UiCampaign>) =>
    setLocalCampaigns(cs => cs.map(c => (c.id === id ? { ...c, ...change(c) } : c)));

  // saved=false — ничего не записано (ошибка уже показана интерцептором axios).
  // submitFailed — черновик записан, но на запуск не отправлен: UI не должен
  // рапортовать об отправке.
  async function saveCampaign(
    data: CampaignForm, isEdit: boolean, submit: boolean,
  ): ReturnType<CampaignOps["save"]> {
    if (!isLive) {
      const sent = submit ? demoSubmission() : {};
      if (isEdit && data.id !== undefined) {
        patchDemo(data.id, c => ({
          ...data,
          launch: { author: c.launch?.author, returnReason: c.launch?.returnReason, ...sent },
        }));
      } else {
        setLocalCampaigns(cs => [...cs, {
          ...data, id: Date.now(), spent: 0, ctr: 0, createdBy: demoUser.id,
          launch: { author: demoUser.name, ...sent },
        }]);
      }
      return { saved: true };
    }
    let id: string;
    try {
      if (isEdit) {
        await ops.update.mutateAsync({ id: String(data.id), form: data });
        id = String(data.id);
      } else {
        id = (await ops.create.mutateAsync(data)).campaign_id;
      }
    } catch {
      return { saved: false };
    }
    return submit && !(await submitCampaign(id))
      ? { saved: true, submitFailed: true } : { saved: true };
  }

  async function submitCampaign(id: UiCampaign["id"]): Promise<boolean> {
    if (!isLive) {
      patchDemo(id, c => ({ launch: { author: c.launch?.author, ...demoSubmission() } }));
      return true;
    }
    try {
      await ops.submit.mutateAsync(String(id));
      return true;
    } catch {
      return false;
    }
  }

  // startsInFuture — активна, но платить начнёт со start_date (B25).
  async function approveCampaign(c: UiCampaign): ReturnType<CampaignOps["approve"]> {
    if (!isLive) {
      patchDemo(c.id, x => ({
        status: "active",
        launch: { ...x.launch, approvedByName: demoUser.name, approvedAt: new Date().toISOString() },
      }));
      return { changed: true, startsInFuture: startsInFuture(c) };
    }
    try {
      const res = await ops.approve.mutateAsync({
        id: String(c.id), submittedAt: c.launch?.submittedAt ?? "",
      });
      return { changed: true, startsInFuture: !!res.starts_in_future };
    } catch {
      return { changed: false };
    }
  }

  async function sendBackCampaign(c: UiCampaign, reason: string): Promise<boolean> {
    if (!isLive) {
      patchDemo(c.id, x => ({ launch: { author: x.launch?.author, returnReason: reason } }));
      return true;
    }
    try {
      await ops.sendBack.mutateAsync({
        id: String(c.id), submittedAt: c.launch?.submittedAt ?? "", reason,
      });
      return true;
    } catch {
      return false;
    }
  }

  async function requestChange(c: UiCampaign, change: UiChangeRequest): Promise<boolean> {
    if (!isLive) {
      patchDemo(c.id, x => ({ changes: [{
        id: crypto.randomUUID(), status: "pending",
        budgetFrom: x.budget, budgetTo: change.budget ?? null,
        endFrom: x.endDate, endTo: change.endDate ?? null,
        requestedBy: demoUser.id, requestedByName: demoUser.name,
        requestedAt: new Date().toISOString(), decidedByName: null, decidedAt: null, reason: null,
      }, ...(x.changes ?? [])] }));
      return true;
    }
    try {
      await ops.requestChange.mutateAsync({ id: String(c.id), change });
      return true;
    } catch {
      return false;
    }
  }

  async function decideChange(
    c: UiCampaign, change: UiChange, decision: ChangeDecision,
  ): Promise<boolean> {
    if (!isLive) {
      const status = ({ approve: "approved", reject: "rejected", withdraw: "withdrawn" } as const)[decision.kind];
      patchDemo(c.id, x => ({
        ...(status === "approved" && {
          budget: change.budgetTo ?? x.budget, endDate: change.endTo ?? x.endDate,
        }),
        changes: x.changes?.map(ch => ch.id !== change.id ? ch : {
          ...ch, status, decidedByName: demoUser.name, decidedAt: new Date().toISOString(),
          reason: decision.kind === "reject" ? decision.reason : null,
        }),
      }));
      return true;
    }
    try {
      await ops.decideChange.mutateAsync({ id: String(c.id), changeId: change.id, decision });
      return true;
    } catch {
      return false;
    }
  }

  async function changeStatus(
    id: UiCampaign["id"], newStatus: UiCampaign["status"],
  ): ReturnType<CampaignOps["changeStatus"]> {
    if (!isLive) {
      const c = localCampaigns.find(x => x.id === id);
      patchDemo(id, () => ({ status: newStatus }));
      return { changed: true, startsInFuture: newStatus === "active" && !!c && startsInFuture(c) };
    }
    const action = statusToAction(newStatus);
    if (!action) return { changed: false };
    try {
      const res = await ops.setStatus.mutateAsync({ id: String(id), action });
      return { changed: true, startsInFuture: !!res.starts_in_future };
    } catch {
      return { changed: false };
    }
  }

  async function deleteCampaign(id: UiCampaign["id"]): Promise<boolean> {
    if (!isLive) {
      setLocalCampaigns(cs => cs.filter(c => c.id !== id));
      return true;
    }
    // Удаление в live — только черновик без истории (B24; иначе 409).
    try {
      await ops.remove.mutateAsync(String(id));
      return true;
    } catch {
      return false; // 403/409 уже показаны axios-интерцептором
    }
  }

  async function archiveCampaign(id: UiCampaign["id"]): Promise<boolean> {
    if (!isLive) {
      patchDemo(id, c => ({ archivedAt: c.archivedAt ?? new Date().toISOString() }));
      return true;
    }
    try {
      await ops.archive.mutateAsync(String(id));
      return true;
    } catch {
      return false; // 403/409 уже показаны axios-интерцептором
    }
  }

  const campaignOps: CampaignOps = {
    isLive,
    save: saveCampaign,
    submit: submitCampaign,
    approve: approveCampaign,
    sendBack: sendBackCampaign,
    requestChange,
    decideChange,
    changeStatus,
    remove: deleteCampaign,
    archive: archiveCampaign,
    showArchived,
    setShowArchived,
  };

  function handleUserSwitch(user: UserRecord) {
    setDemoUser(user);
    if (!canOpen(chosenPage, user.role)) setPage("dashboard");
  }

  // Ops страницы «Пользователи»: в live — /auth/users (право users; правила
  // для ADMIN-аккаунтов — на странице и на сервере), иначе локально.
  const usersOps: LiveUsersOps | null = isLive && canManageUsers
    ? {
        enabled: true,
        users: adminUsers.query.data ?? [],
        loading: adminUsers.query.isLoading,
        save: async (data, isEdit) => {
          try {
            if (isEdit) {
              await adminUsers.update.mutateAsync({
                id: String(data.id),
                patch: { full_name: data.name, role: toAdminRole(data.role) },
              });
            } else {
              await adminUsers.create.mutateAsync({
                email: data.email,
                password: data.password ?? "",
                full_name: data.name,
                role: toAdminRole(data.role),
              });
            }
            return true;
          } catch { return false; }
        },
        changeRole: async (id, uiRole) => {
          try {
            await adminUsers.update.mutateAsync({
              id: String(id), patch: { role: toAdminRole(uiRole) },
            });
            return true;
          } catch { return false; }
        },
        deactivate: async (id) => {
          try {
            await adminUsers.update.mutateAsync({
              id: String(id), patch: { is_active: false },
            });
            return true;
          } catch { return false; }
        },
        resetCode: async (id) => {
          try {
            await adminUsers.resetCode.mutateAsync(String(id));
            return true;
          } catch { return false; }
        },
        // Фаза 26: матрица прав из /roles/permissions (uppercase → lowercase).
        perms: {
          matrix: rolePerms.query.data ? {
            admin: rolePerms.query.data.ADMIN,
            marketer: rolePerms.query.data.MARKETER,
            analyst: rolePerms.query.data.ANALYST,
            support: rolePerms.query.data.SUPPORT,
          } : null,
          toggle: async (uiRole, key, next) => {
            try {
              await rolePerms.update.mutateAsync({
                role: toAdminRole(uiRole), permissions: { [key]: next },
              });
              return true;
            } catch { return false; }
          },
        },
      }
    : null;

  // ── Login-гейт live-режима ─────────────────────────────────────────────────
  if (health.campaigns && !authed) {
    if (!authChecked) {
      return (
        <div style={{
          minHeight: "100vh", display: "flex", alignItems: "center",
          justifyContent: "center", color: "#94a3b8",
          fontFamily: "'Inter', sans-serif", background: "#f1f5f9",
        }}>Проверка сессии…</div>
      );
    }
    return <Login onLogin={handleLogin} />;
  }
  if (health.campaigns && mustChangePassword) {
    return (
      <ChangePassword
        email={authUser.email}
        onChanged={handleAccountReady}
        onLogout={handleLogout}
      />
    );
  }
  if (health.campaigns && mustSetLoginCode) {
    return <LoginCode email={authUser.email} onDone={handleAccountReady} onLogout={handleLogout} />;
  }

  const liveLimits: LiveMlLimits | null = isLive ? {
    state: panelState(mlLimits.query),
    retry: () => mlLimits.query.refetch(),
    initial: mlLimits.query.data ?? null,
    // published=false — записано в БД, но ещё не действует (503, B39).
    save: async (limits, globalEnabled) => {
      try {
        const { published } = await mlLimits.save.mutateAsync({ limits, globalEnabled });
        return { saved: true, published };
      } catch { return { saved: false }; }
    },
  } : null;

  const page = !currentUser.perms.dashboard && chosenPage === "dashboard"
    ? firstPage(currentUser.perms) : chosenPage;
  const pageTitle = PAGE_TITLES[page] ?? { title: "CashBack Admin", subtitle: "" };
  const topBarProps = {
    ...pageTitle,
    action: health.checked ? (
      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
        {isLive && lastEventAt != null && <RealtimeIndicator lastEventAt={lastEventAt} />}
        <DataSourceBadge live={isLive} />
      </div>
    ) : null,
  };

  return (
    <AppShell
      currentPage={page}
      onNavigate={setPage}
      topBarProps={topBarProps}
      currentUser={currentUser}
      onUserSwitch={handleUserSwitch}
      onLogout={health.campaigns && authed ? handleLogout : null}
      campaigns={campaigns}
    >
      {isLive && liveQ.isError && (
        <LiveStatus state="error" onRetry={() => liveQ.refetch()}
          errorText="Не удалось загрузить кампании: сервер ответил ошибкой. Демо-данные в live-режиме не показываются."
          style={{ marginBottom: 16 }} />
      )}
      <ReferenceContext.Provider value={referenceData}>
      <ErrorBoundary>
        {page === "dashboard"    && <Dashboard onNavigate={setPage} currentUser={currentUser} campaigns={campaigns} isLive={isLive} />}
        {page === "campaigns"    && <Campaigns currentUser={currentUser} wizardVariant="steps" campaigns={showArchived ? listedCampaigns : campaigns} ops={campaignOps} />}
        {page === "analytics"    && <Analytics campaigns={campaigns} isLive={isLive} />}
        {page === "experiments"  && <Experiments currentUser={currentUser} isLive={isLive} />}
        {page === "explanations" && <Explanations campaignsOnline={isLive} />}
        {page === "ml_limits"    && (
          <MlLimits currentUser={currentUser} liveLimits={liveLimits} />
        )}
        {page === "customers" && <Customers isLive={isLive} isAdmin={currentUser.role === "admin"} />}
        {page === "payouts" && <Payouts isLive={isLive} />}
        {page === "operations" && currentUser.role === "admin" && <Operations isLive={isLive} />}
        {page === "journal" && currentUser.role === "admin" && <Journal isLive={isLive} />}
        {page === "users" && (isLive && !usersOps ? (
          // B51: в live без права «Пользователи» — отказ, а не мок-список.
          <div data-testid="users-no-access" style={{ padding: 24, color: "#64748b", fontSize: 13 }}>
            Нужно право «Пользователи» — обратитесь к администратору.
          </div>
        ) : <Users currentUser={currentUser} liveUsers={usersOps} />)}
      </ErrorBoundary>
      </ReferenceContext.Provider>
    </AppShell>
  );
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
      staleTime: 30_000,
    },
  },
});

const App = () => (
  <QueryClientProvider client={queryClient}>
    <AppContent />
    <Toaster position="top-right" richColors />
  </QueryClientProvider>
);

export default App;
