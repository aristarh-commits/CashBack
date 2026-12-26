import { useMemo, useState } from "react";
import * as Recharts from "recharts";
import { MCC_CATEGORIES, computeActivityMatrix } from "@/data/mockData";
import { Button, Card, LiveStatus, ProgressBar, StatCard, StatusBadge, Table, type TableColumn } from "../UI";
import { effectSummary, trendLabel } from "../uiFormat";
import type { UiCampaign } from "@/shared/api/adapters";
import {
  panelState, useLiveKpis, useLiveMatrix, useLiveTrend, type PanelState,
} from "@/shared/api/live";
import { PERIOD_DAYS, type CurrentUser, type Period } from "@/shared/model";

/** Состояние панели; noperm — live без права «Аналитика» (B50). */
type DashboardPanelState = PanelState | "noperm";
type ChartRow = Record<string, string | number>;

const fmt = (n: number) =>
  n >= 1000000 ? (n/1000000).toFixed(1) + "М" : n >= 1000 ? (n/1000).toFixed(0) + "К" : String(n);
const fmtRub = (n: number) =>
  n >= 1000000 ? "₽"+(n/1000000).toFixed(1)+"М" : "₽"+(n/1000).toFixed(0)+"К";

/** Сводка «Все кампании»: активные и на паузе — как в /analytics/kpis. */
const inTotals = (c: UiCampaign) => c.status === "active" || c.status === "paused";

// ── Seed-based random (deterministic per seed) ─────────────────────────────
function seededRng(seed: number) {
  let s = seed;
  return () => { s = (s * 16807 + 0) % 2147483647; return (s - 1) / 2147483646; };
}

// ── Generate trend data reactive to period + campaign filter ───────────────
function buildTrendData(days: number, campaignMultiplier: number): ChartRow[] {
  const rng = seededRng(42 + days);
  const data: ChartRow[] = [];
  const base = new Date("2026-04-01");
  base.setDate(base.getDate() + (30 - days));
  for (let i = 0; i < days; i++) {
    const d = new Date(base);
    d.setDate(d.getDate() + i);
    const label = `${d.getDate().toString().padStart(2,"0")}.${(d.getMonth()+1).toString().padStart(2,"0")}`;
    const trend = 1 + i * 0.015;
    data.push({
      date: label,
      premium: Math.round((800  + rng()*400)  * trend * campaignMultiplier),
      mass:    Math.round((3200 + rng()*1200) * trend * campaignMultiplier),
      young:   Math.round((1500 + rng()*600)  * trend * campaignMultiplier),
    });
  }
  return data;
}

// ── Compute KPIs from campaign + period ────────────────────────────────────
function computeKPIs(filtered: UiCampaign[], period: Period) {
  const m = { "7d": 0.23, "30d": 1, "90d": 2.8 }[period];

  if (!filtered.length) return { reach: 0, spent: 0, budget: 0, ctr: 0, count: 0 };

  const reach   = Math.round(filtered.reduce((s,c) => s + c.reach, 0) * Math.min(m, 1));
  const spent   = Math.round(filtered.reduce((s,c) => s + c.spent, 0) * Math.min(m, 1));
  const budget  = filtered.reduce((s,c) => s + c.budget, 0);
  const ctr     = filtered.reduce((s,c) => s + c.ctr, 0) / filtered.length;
  return { reach, spent, budget, ctr: isNaN(ctr) ? 0 : ctr, count: filtered.length };
}

function Dashboard({ onNavigate, currentUser, campaigns: CAMPAIGNS, isLive }: {
  onNavigate: (page: string) => void;
  currentUser: CurrentUser;
  campaigns: UiCampaign[];
  isLive: boolean;
}) {
  const { perms } = currentUser;

  const [period, setPeriod] = useState<Period>("30d");
  const [campaignFilter, setCampaignFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState("active");

  const periodDays = PERIOD_DAYS[period];
  // /analytics/* требуют право analytics (этап B): без него — клиентский
  // расчёт по кампаниям, а не 403 на каждом рендере дашборда.
  const analyticsLive = isLive && !!perms.analytics;

  // Live-матрица отклика из /analytics/segment-matrix (только когда API онлайн)
  const liveMatrixQ = useLiveMatrix(periodDays, analyticsLive);
  // Live-динамика принятых из /analytics/daily-trend (фаза 16)
  const liveTrendQ = useLiveTrend(
    campaignFilter !== "all" ? campaignFilter : null,
    periodDays,
    analyticsLive,
  );

  // Campaigns available for filter
  const filterableCampaigns = CAMPAIGNS.filter(c => c.status !== "draft");
  const displayedCampaigns = useMemo(() => {
    if (campaignFilter !== "all") return CAMPAIGNS.filter(c => String(c.id) === campaignFilter);
    if (statusFilter === "all") return CAMPAIGNS;
    return CAMPAIGNS.filter(c => c.status === statusFilter);
  }, [CAMPAIGNS, campaignFilter, statusFilter]);

  // Reactive KPIs: live — из /analytics/kpis (единый источник с аналитикой),
  // иначе клиентский расчёт по mock-кампаниям (фаза 24).
  const liveKpisQ = useLiveKpis(
    campaignFilter !== "all" ? campaignFilter : null,
    periodDays, null, analyticsLive,
  );
  const liveKpis = isLive ? liveKpisQ.data : null;
  // B10 / B50: в live — только данные API; без права analytics — честное
  // «нужно право», а не клиентская модель с множителями периода.
  const NO_PERM = "noperm";
  const kpisState: DashboardPanelState   = !isLive ? "ready" : analyticsLive ? panelState(liveKpisQ) : NO_PERM;
  const trendState: DashboardPanelState  = !isLive ? "ready" : analyticsLive ? panelState(liveTrendQ) : NO_PERM;
  const matrixState: DashboardPanelState = !isLive ? "ready"
    : analyticsLive ? panelState(liveMatrixQ, d => !d?.rows?.length) : NO_PERM;
  const kpis = useMemo(() => {
    const sel = CAMPAIGNS.filter(
      campaignFilter === "all" ? inTotals : c => String(c.id) === campaignFilter);
    if (!isLive) return computeKPIs(sel, period);
    if (liveKpis) return liveKpis;
    // Без /kpis — только то, что есть в самих кампаниях: расход и бюджет
    // за всё время (охват и CTR без права analytics не показываем).
    return {
      reach: 0, ctr: 0, count: sel.length, trends: null,
      spent: sel.reduce((sum, c) => sum + c.spent, 0),
      budget: sel.reduce((sum, c) => sum + c.budget, 0),
    };
  }, [isLive, CAMPAIGNS, campaignFilter, period, liveKpis]);
  const kpiReady = kpisState === "ready";
  const kpiSub = (text: string) => ({
    [NO_PERM]: "нужно право «Аналитика»", error: "ошибка загрузки", loading: "загрузка…",
  } as Partial<Record<DashboardPanelState, string>>)[kpisState] ?? text;

  // Reactive trend data: live-ряды из API, иначе — модельная динамика (демо)
  const liveTrend = isLive ? liveTrendQ.data : null;
  const trendData = useMemo(() => {
    if (isLive) return liveTrend ?? [];
    const selectedCampaigns = campaignFilter === "all"
      ? CAMPAIGNS.filter(c => c.status === "active")
      : CAMPAIGNS.filter(c => String(c.id) === campaignFilter);
    // New campaign with no data → flat zero line
    const hasData = selectedCampaigns.length === 0 || selectedCampaigns.every(c => c.spent === 0 && c.ctr === 0);
    if (hasData) return buildTrendData(periodDays, 0);
    const reachMultiplier = selectedCampaigns.reduce((s,c) => s + c.reach, 0) / 1016500;
    return buildTrendData(periodDays, Math.max(0.1, reachMultiplier));
  }, [isLive, CAMPAIGNS, periodDays, campaignFilter, liveTrend]);

  // Reactive heatmap: live-строки из API, иначе mock-матрица (демо)
  const heatmapData = useMemo(() => {
    if (isLive) return liveMatrixQ.data?.rows ?? [];
    const selectedCampaign = campaignFilter === "all"
      ? null
      : CAMPAIGNS.find(c => String(c.id) === campaignFilter) ?? null;
    return computeActivityMatrix(selectedCampaign, period).rows;
  }, [CAMPAIGNS, campaignFilter, period, isLive, liveMatrixQ.data]);

  // Trend direction changes with period
  const trendReach = period === "7d" ? 4.2  : period === "30d" ? 12.4  : 28.6;
  const trendSpent = period === "7d" ? -1.1 : period === "30d" ? -3.1  : -8.4;
  const trendCTR   = period === "7d" ? 2.1  : period === "30d" ? 5.8   : 14.2;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 24, maxWidth: 1400 }}>

      {/* Filter Bar */}
      <div style={{ display: "flex", gap: 12, alignItems: "flex-end", flexWrap: "wrap", background: "white", borderRadius: 12, padding: "14px 20px", border: "1px solid #e8edf4" }}>
        {/* Campaign select */}
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <label style={{ fontSize: 11, fontWeight: 600, color: "#8896a8", textTransform: "uppercase", letterSpacing: "0.5px" }}>Кампания</label>
          <select value={campaignFilter} onChange={e => { setCampaignFilter(e.target.value); }}
            style={{ padding: "8px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 13, fontFamily: "inherit", background: "white", color: "#0d1929", outline: "none", minWidth: 200 }}>
            <option value="all">Все кампании</option>
            {filterableCampaigns.map(c => <option key={c.id} value={String(c.id)}>{c.name}</option>)}
          </select>
        </div>

        {/* Status filter (only when "all" campaigns) */}
        {campaignFilter === "all" && (
          <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            <label style={{ fontSize: 11, fontWeight: 600, color: "#8896a8", textTransform: "uppercase", letterSpacing: "0.5px" }}>Статус в списке</label>
            <div style={{ display: "flex", background: "#f8fafc", borderRadius: 8, padding: 3, border: "1px solid #e2e8f0" }}>
              {[{ v: "active", l: "Активные" }, { v: "paused", l: "Пауза" }, { v: "all", l: "Все" }].map(f => (
                <button key={f.v} onClick={() => setStatusFilter(f.v)} style={{
                  padding: "6px 14px", borderRadius: 6, fontSize: 12, fontWeight: 600,
                  border: "none", cursor: "pointer", transition: "all 0.15s",
                  background: statusFilter === f.v ? "oklch(0.55 0.18 230)" : "transparent",
                  color: statusFilter === f.v ? "white" : "#64748b",
                }}>{f.l}</button>
              ))}
            </div>
          </div>
        )}

        {/* Period */}
        <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
          <label style={{ fontSize: 11, fontWeight: 600, color: "#8896a8", textTransform: "uppercase", letterSpacing: "0.5px" }}>Период</label>
          <div style={{ display: "flex", background: "#f8fafc", borderRadius: 8, padding: 3, border: "1px solid #e2e8f0" }}>
            {([{ v: "7d", l: "7 дн." }, { v: "30d", l: "30 дн." }, { v: "90d", l: "90 дн." }] as const).map(p => (
              <button key={p.v} onClick={() => setPeriod(p.v)} style={{
                padding: "6px 14px", borderRadius: 6, fontSize: 12, fontWeight: 600,
                border: "none", cursor: "pointer", transition: "all 0.15s",
                background: period === p.v ? "oklch(0.55 0.18 230)" : "transparent",
                color: period === p.v ? "white" : "#64748b",
              }}>{p.l}</button>
            ))}
          </div>
        </div>

        <div style={{ marginLeft: "auto", fontSize: 12, color: "#94a3b8" }}>
          Обновлено: {new Date().toLocaleDateString("ru")} {new Date().toLocaleTimeString("ru", { hour: "2-digit", minute: "2-digit" })}
        </div>
      </div>

      {/* Ошибка /kpis — явная ошибка с повтором, а не «нет данных» (B10). */}
      {kpisState === "error" && (
        <LiveStatus state="error" onRetry={() => liveKpisQ.refetch()}
          errorText="Сводные показатели не загрузились: сервер ответил ошибкой." />
      )}

      {/* KPI Row — reactive. Фиктивные %-тренды скрываем в live-режиме. */}
      <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 16 }}>
        <StatCard
          label="Кампаний в выборке"
          value={kpis.count}
          sub={campaignFilter === "all"
            ? `активные и на паузе, из ${CAMPAIGNS.length} всего` : `из ${CAMPAIGNS.length} всего`}
          color="oklch(0.65 0.18 230)" icon="megaphone"
        />
        <StatCard
          label="Охват аудитории"
          value={kpiReady ? fmt(kpis.reach) : "—"}
          sub={kpiSub("уникальных клиентов")}
          trend={!isLive ? trendReach : kpiReady ? liveKpis?.trends.reach : undefined}
          trendCaption={trendLabel(period)}
          color="oklch(0.65 0.18 200)" icon="users"
        />
        <StatCard
          label="Израсходовано"
          value={kpiReady || kpisState === NO_PERM ? fmtRub(kpis.spent) : "—"}
          sub={kpiReady || kpisState === NO_PERM
            ? (kpis.budget > 0 ? `из ${fmtRub(kpis.budget)} бюджета` : "бюджет не задан")
            : kpiSub("")}
          trend={!isLive ? trendSpent : kpiReady ? liveKpis?.trends.spent : undefined}
          trendCaption={trendLabel(period)}
          color="oklch(0.65 0.18 30)" icon="banknote"
        />
        <StatCard
          label="Средний CTR"
          value={kpiReady ? kpis.ctr.toFixed(1) + "%" : "—"}
          sub={kpiSub("по выбранным кампаниям")}
          trend={!isLive ? trendCTR : kpiReady ? liveKpis?.trends.ctr : undefined}
          trendCaption={trendLabel(period)}
          color="oklch(0.65 0.18 160)" icon="target"
        />
      </div>

      {/* Trend Chart + Heatmap — reactive */}
      <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr", gap: 16 }}>
        <TrendChart data={trendData} period={period} campaignFilter={campaignFilter} campaigns={CAMPAIGNS} isLive={isLive} isLiveData={!!liveTrend?.length}
          state={trendState} onRetry={() => liveTrendQ.refetch()} />
        <MccHeatmap data={heatmapData} campaignFilter={campaignFilter} campaigns={CAMPAIGNS} isLive={isLive}
          state={matrixState} onRetry={() => liveMatrixQ.refetch()} />
      </div>

      {/* Top Campaigns — reactive to status filter */}
      <TopCampaigns
        campaigns={displayedCampaigns}
        onNavigate={onNavigate}
        canCreate={perms.campaigns_create}
        statusFilter={statusFilter}
        campaignFilter={campaignFilter}
      />
    </div>
  );
}

// ── Trend Chart ───────────────────────────────────────────────────────────────
function TrendChart({ data, period, campaignFilter, campaigns, isLive, isLiveData, state, onRetry }: {
  data: ChartRow[];
  period: Period;
  campaignFilter: string;
  campaigns: UiCampaign[];
  isLive: boolean;
  isLiveData: boolean;
  state: DashboardPanelState;
  onRetry: () => void;
}) {
  const colors: Record<string, string> = {
    premium:  "oklch(0.65 0.18 230)",
    mass:     "oklch(0.65 0.18 160)",
    young:    "oklch(0.65 0.18 40)",
    senior:   "oklch(0.65 0.12 300)",
    business: "oklch(0.55 0.10 220)",
  };
  const labels: Record<string, string> = {
    premium: "Премиум", mass: "Массовый", young: "Молодежь",
    senior: "Средний класс", business: "Бизнес",
  };
  // Модельные (демо) ряды содержат только 3 корзины — рисуем то, что есть.
  const activeKeys = Object.keys(colors).filter(k => data.some(row => row[k] != null));
  const interval = { 7: 1, 30: 4, 90: 9 }[data.length] ?? 4;

  const campaignName = campaignFilter !== "all"
    ? campaigns.find(c => String(c.id) === campaignFilter)?.name
    : null;

  return (
    <Card style={{ padding: 24 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 20 }}>
        <div>
          <div style={{ fontSize: 15, fontWeight: 700, color: "#0d1929" }}>Динамика принятых предложений</div>
          <div style={{ fontSize: 12, color: "#8896a8", marginTop: 2 }}>
            {campaignName ? `Кампания: ${campaignName}` : `Последние ${PERIOD_DAYS[period]} дней`}
            {isLive && isLiveData && <> · <strong style={{ color: "oklch(0.45 0.15 160)" }}>live API</strong></>}
          </div>
        </div>
        <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
          {activeKeys.map(k => (
            <div key={k} style={{ display: "flex", alignItems: "center", gap: 5, fontSize: 12, color: "#64748b" }}>
              <div style={{ width: 12, height: 3, borderRadius: 2, background: colors[k] }}></div>
              {labels[k]}
            </div>
          ))}
        </div>
      </div>
      {state !== "ready" ? (
        <LiveStatus state={state === "noperm" ? "empty" : state} onRetry={onRetry}
          emptyText={state === "noperm" ? "Нужно право «Аналитика»" : "Нет принятых предложений за выбранный период"}
          style={{ minHeight: 120, justifyContent: "center" }} />
      ) : (
      <Recharts.ResponsiveContainer width="100%" height={220}>
        <Recharts.LineChart data={data} margin={{ top: 5, right: 10, left: -10, bottom: 0 }}>
          <Recharts.CartesianGrid strokeDasharray="3 3" stroke="#f1f5f9" vertical={false} />
          <Recharts.XAxis dataKey="date" tick={{ fontSize: 10, fill: "#94a3b8" }} tickLine={false} axisLine={false} interval={interval} />
          <Recharts.YAxis tick={{ fontSize: 10, fill: "#94a3b8" }} tickLine={false} axisLine={false} tickFormatter={v => v >= 1000 ? (v/1000).toFixed(0)+"К" : String(v)} />
          <Recharts.Tooltip
            contentStyle={{ background: "white", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 12 }}
            formatter={(v, n) => [v.toLocaleString("ru"), labels[n]]}
          />
          {activeKeys.map(k => (
            <Recharts.Line key={k} type="monotone" dataKey={k} stroke={colors[k]} strokeWidth={2} dot={false} activeDot={{ r: 4 }} />
          ))}
        </Recharts.LineChart>
      </Recharts.ResponsiveContainer>
      )}
    </Card>
  );
}

// ── MCC Heatmap ───────────────────────────────────────────────────────────────
function MccHeatmap({ data, campaignFilter, campaigns, isLive, state, onRetry }: {
  data: ChartRow[];
  campaignFilter: string;
  campaigns: UiCampaign[];
  isLive: boolean;
  state: DashboardPanelState;
  onRetry: () => void;
}) {
  const segments = ["premium", "mass", "young", "senior", "business"];
  const segLabels: Record<string, string> = { premium: "Прем", mass: "Масс", young: "Мол", senior: "Сред", business: "Бизн" };

  function heatColor(v: number) {
    if (v >= 80) return { bg: "oklch(0.92 0.08 160)", color: "oklch(0.35 0.15 160)" };
    if (v >= 60) return { bg: "oklch(0.93 0.06 230)", color: "oklch(0.40 0.14 230)" };
    if (v >= 40) return { bg: "#f8fafc", color: "#64748b" };
    return { bg: "#fff", color: "#cbd5e1" };
  }

  // Highlight categories from selected campaign
  const selectedCats = new Set<string | number>();
  if (campaignFilter !== "all") {
    const camp = campaigns.find(c => String(c.id) === campaignFilter);
    camp?.categories.forEach(code => {
      const name = MCC_CATEGORIES.find(m => m.code === code)?.name;
      if (name) selectedCats.add(name);
    });
  }

  return (
    <Card style={{ padding: 24 }}>
      <div style={{ fontSize: 15, fontWeight: 700, color: "#0d1929", marginBottom: 4 }}>Активность по MCC</div>
      <div style={{ fontSize: 12, color: "#8896a8", marginBottom: 16 }}>
        {isLive ? "CTR по всем кампаниям (API), %" : campaignFilter !== "all" ? "По выбранной кампании" : "Тепловая карта отклика, %"}
      </div>
      {state !== "ready" ? (
        <LiveStatus state={state === "noperm" ? "empty" : state} onRetry={onRetry}
          emptyText={state === "noperm" ? "Нужно право «Аналитика»" : "Нет показов предложений за выбранный период"} />
      ) : (<>
      <div style={{ overflowX: "auto" }}>
        <table style={{ width: "100%", borderCollapse: "separate", borderSpacing: "2px", fontSize: 11 }}>
          <thead>
            <tr>
              <th style={{ textAlign: "left", color: "#94a3b8", fontWeight: 600, paddingRight: 8, paddingBottom: 6, fontSize: 10 }}>Категория</th>
              {segments.map(s => (
                <th key={s} style={{ color: "#94a3b8", fontWeight: 600, textAlign: "center", fontSize: 10, paddingBottom: 6 }}>{segLabels[s]}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.map((row, i) => {
              const isHighlighted = selectedCats.has(row.category);
              return (
                <tr key={i} style={{ background: isHighlighted ? "oklch(0.97 0.03 230)" : "transparent" }}>
                  <td style={{
                    fontSize: 11, color: isHighlighted ? "oklch(0.40 0.18 230)" : "#374151",
                    paddingRight: 8, paddingBottom: 3, whiteSpace: "nowrap",
                    fontWeight: isHighlighted ? 700 : 500,
                  }}>
                    {isHighlighted && "● "}{row.category}
                  </td>
                  {segments.map(s => {
                    const v = Number(row[s]);
                    const c = heatColor(v);
                    return (
                      <td key={s} style={{ textAlign: "center", paddingBottom: 3 }}>
                        <div style={{
                          background: c.bg, color: c.color,
                          borderRadius: 4, padding: "3px 4px",
                          fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, fontSize: 11,
                          minWidth: 30, display: "inline-block",
                          outline: isHighlighted ? "1px solid oklch(0.75 0.10 230)" : "none",
                        }}>{v}</div>
                      </td>
                    );
                  })}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div style={{ display: "flex", gap: 12, marginTop: 16, flexWrap: "wrap" }}>
        {[{l:"≥80%",bg:"oklch(0.92 0.08 160)"},{l:"60-79%",bg:"oklch(0.93 0.06 230)"},{l:"40-59%",bg:"#f8fafc"},{l:"<40%",bg:"#fff"}].map(item => (
          <div key={item.l} style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10, color: "#94a3b8" }}>
            <div style={{ width: 14, height: 14, borderRadius: 3, background: item.bg, border: "1px solid #e2e8f0" }}></div>
            {item.l}
          </div>
        ))}
        {campaignFilter !== "all" && (
          <div style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 10, color: "oklch(0.40 0.18 230)", fontWeight: 600 }}>
            ● категории кампании
          </div>
        )}
      </div>
      </>)}
    </Card>
  );
}

// ── Top Campaigns ─────────────────────────────────────────────────────────────
function TopCampaigns({ campaigns, onNavigate, canCreate, statusFilter, campaignFilter }: {
  campaigns: UiCampaign[];
  onNavigate: (page: string) => void;
  canCreate: boolean;
  statusFilter: string;
  campaignFilter: string;
}) {
  // Сначала доказанный прирост, затем кампании, которые больше потратили.
  const perRuble = (c: UiCampaign) => c.effect?.extraPerRuble ?? -1;
  const sorted = [...campaigns]
    .sort((a, b) => perRuble(b) - perRuble(a) || b.spent - a.spent)
    .slice(0, 5);

  const title = campaignFilter !== "all"
    ? "Детали выбранной кампании"
    : statusFilter === "active" ? "Топ-5 активных кампаний по эффекту"
    : statusFilter === "paused" ? "Приостановленные кампании"
    : "Все кампании по эффекту";

  const columns: TableColumn<UiCampaign>[] = [
    { key: "name", label: "Кампания", render: (_, r) => (
      <div>
        <div style={{ fontWeight: 600, color: "#0d1929", marginBottom: 2 }}>{r.name}</div>
        <StatusBadge status={r.status} />
      </div>
    )},
    { key: "cashbackRate", label: "Кэшбэк", align: "center", render: (_, r) => (
      <span style={{ fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, color: "oklch(0.45 0.18 160)" }}>{r.cashbackRate}%</span>
    )},
    { key: "spent", label: "Расход / Бюджет", render: (_, r) => (
      <div style={{ minWidth: 140 }}>
        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: "#64748b", marginBottom: 4 }}>
          <span>{fmtRub(r.spent)}</span><span>{fmtRub(r.budget)}</span>
        </div>
        <ProgressBar value={r.spent} max={r.budget} color="oklch(0.65 0.18 230)" />
      </div>
    )},
    { key: "ctr", label: "CTR", align: "center", render: (_, r) => (
      <span style={{ fontFamily: "'JetBrains Mono', monospace", fontWeight: 600, color: "#374151" }}>{r.ctr > 0 ? r.ctr + "%" : "—"}</span>
    )},
    { key: "effect", label: "Эффект", align: "center", render: (_, r) => {
      const { text, hint, proven } = effectSummary(r.effect);
      return <span title={hint} style={{ fontSize: 13, fontWeight: 600, whiteSpace: "nowrap", color: proven ? "oklch(0.45 0.18 160)" : "#64748b" }}>{text}</span>;
    }},
  ];

  return (
    <Card style={{ padding: 0, overflow: "hidden" }}>
      <div style={{ padding: "20px 24px 0", display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <div>
          <div style={{ fontSize: 15, fontWeight: 700, color: "#0d1929" }}>{title}</div>
          <div style={{ fontSize: 12, color: "#8896a8", marginTop: 2 }}>
            {sorted.length} кампани{sorted.length === 1 ? "я" : sorted.length < 5 ? "и" : "й"}
          </div>
        </div>
        {canCreate && (
          <Button variant="primary" size="sm" onClick={() => onNavigate("campaigns")}>
            <span>+</span> Новая кампания
          </Button>
        )}
      </div>
      <div style={{ marginTop: 16 }}>
        {sorted.length > 0
          ? <Table columns={columns} rows={sorted} onRowClick={() => onNavigate("campaigns")} />
          : <div style={{ textAlign: "center", padding: "32px", color: "#94a3b8", fontSize: 14 }}>Нет кампаний для отображения</div>
        }
      </div>
    </Card>
  );
}

export default Dashboard;
