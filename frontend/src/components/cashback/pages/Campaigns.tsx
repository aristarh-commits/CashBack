import { useRef, useState } from "react";
import type { ReactNode } from "react";
import { Button, Input, ProgressBar, StatusBadge, Toast } from "../UI";
import { Icon } from "../Icon";
import { effectSummary } from "../uiFormat";
import type { CampaignForm, UiCampaign, UiChange, UiChangeRequest } from "@/shared/api/adapters";
import { useAudienceEstimate } from "@/shared/api/live";
import type { AudienceEstimate } from "@/shared/api/types";
import {
  useReferenceData, type CampaignOps, type ChangeDecision, type CurrentUser, type MccOption,
  type SegmentOption, type ToastMessage,
} from "@/shared/model";

// «2026-07-01» → «01.07.2026» (даты кампаний в UI — дни, без часового пояса).
const fmtDay = (d?: string) => (d ? d.split("-").reverse().join(".") : d);

// B24: история — рекомендации или начисления (live: hasHistory из адаптера);
// у демо-кампаний её признак — расход бюджета.
const hasHistory = (c: UiCampaign) => c.hasHistory ?? c.spent > 0;

const fmt = (n: number) =>
  n >= 1000000 ? (n/1000000).toFixed(1) + "М" : n >= 1000 ? (n/1000).toFixed(0) + "К" : String(n);
const fmtRubShort = (n: number) =>
  n >= 1000000 ? "₽" + (n/1000000).toFixed(1) + "М" : "₽" + (n/1000).toFixed(0) + "К";
const fmtRub = (n: number) => "₽" + n.toLocaleString("ru");
const fmtRubSigned = (n: number, exact = false) =>
  (n < 0 ? "−" : "") + (Math.abs(n) >= 1000 && !exact ? fmtRubShort(Math.abs(n)) : fmtRub(Math.round(Math.abs(n))));
const fmtMoment = (iso: string) => new Date(iso).toLocaleString("ru", {
  day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
});
/** Черновик отправлен на запуск и ждёт подтверждения другого сотрудника. */
const awaitsLaunch = (c: UiCampaign) => c.status === "draft" && !!c.launch?.submittedAt;
/** Запущена и ещё не завершена: бюджет можно пополнить, срок — продлить. */
const isRunning = (c: UiCampaign) => (c.status === "active" || c.status === "paused") && !c.archivedAt;
/** Запрос на пополнение или продление, по которому нет решения. */
const pendingChange = (c: UiCampaign) =>
  (isRunning(c) ? c.changes?.find(ch => ch.status === "pending") : undefined);
const changeSummary = (ch: UiChange) => [
  ch.budgetTo !== null && `бюджет ${fmtRub(ch.budgetFrom)} → ${fmtRub(ch.budgetTo)}`,
  ch.endTo !== null && `окончание ${fmtDay(ch.endFrom)} → ${fmtDay(ch.endTo)}`,
].filter(Boolean).join(", ");
/** Идёт, но новых предложений не делает: остался запас бюджета для принятых. */
const offersStopped = (c: UiCampaign) => c.status === "active" && !c.archivedAt && !!c.offersStopped;
/** Доля бюджета, %: у кампании без бюджета — 0, а не NaN. */
const spentPct = (c: UiCampaign) => (c.budget > 0 ? Math.round(c.spent / c.budget * 100) : 0);

// ── Campaigns List ─────────────────────────────────────────────────────────────
function Campaigns({ currentUser, wizardVariant, campaigns, ops }: {
  currentUser: CurrentUser;
  wizardVariant?: "steps" | "vertical";
  campaigns: UiCampaign[];
  ops: CampaignOps;
}) {
  const { segments, mccCategories } = useReferenceData();
  const [filter, setFilter] = useState("all");
  const [search, setSearch] = useState("");
  // Карточка — всегда из свежего списка: запускают то, что на экране.
  const [selectedId, setSelectedId] = useState<UiCampaign["id"] | null>(null);
  const selected = campaigns.find(c => c.id === selectedId) ?? null;
  const [showWizard, setShowWizard] = useState(false);
  const [editCampaign, setEditCampaign] = useState<UiCampaign | null>(null);
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const { perms } = currentUser;
  const { isLive } = ops;

  const STATUS_FILTERS = [
    { id: "all", label: "Все" },
    { id: "active", label: "Активные" },
    { id: "paused", label: "Приостановленные" },
    { id: "draft", label: "Черновики" },
    { id: "waiting", label: "Ждут решения" },
    { id: "completed", label: "Завершённые" },
  ];
  // Работающая кампания с запросом на изменение — и в своей вкладке, и в «Ждут решения».
  const inTab = (c: UiCampaign, tab: string) =>
    tab === "all" || (tab === "waiting" ? awaitsLaunch(c) || !!pendingChange(c)
      : c.status === tab && !awaitsLaunch(c));

  const filtered = campaigns.filter(c => {
    const matchStatus = inTab(c, filter);
    const matchSearch = !search || c.name.toLowerCase().includes(search.toLowerCase());
    return matchStatus && matchSearch;
  });

  // Возвращает true, если кампания записана (визард закрывается).
  async function handleSaveCampaign(data: CampaignForm, submit: boolean) {
    const isEdit = !!editCampaign;
    const res = await ops.save(data, isEdit, submit);
    if (!res.saved) return false; // ошибка уже показана toast-интерцептором API-клиента
    if (res.submitFailed) {
      // Черновик записан — отправить его можно из карточки. Визард всё равно
      // закрываем: повторная «Отправка» создала бы дубль.
      setToast({
        msg: isEdit
          ? "Изменения сохранены, но отправить кампанию на запуск не удалось"
          : "Кампания сохранена как черновик — отправить её на запуск не удалось",
        type: "error",
      });
    } else {
      setToast({
        msg: isEdit
          ? (submit ? "Кампания обновлена и отправлена на запуск" : "Кампания обновлена")
          : (submit ? "Кампания создана и отправлена на запуск" : "Кампания создана и добавлена в список"),
        type: "success",
      });
    }
    setShowWizard(false);
    setEditCampaign(null);
    return true;
  }

  async function handleStatusChange(id: UiCampaign["id"], newStatus: UiCampaign["status"]) {
    const res = await ops.changeStatus(id, newStatus);
    if (!res.changed) return;
    const labels = { active: "запущена", paused: "приостановлена", completed: "завершена", draft: "обновлена" };
    announceLaunch(res.startsInFuture, campaigns.find(c => c.id === id), `Кампания ${labels[newStatus]}`);
  }

  // B25: активна, но платить начнёт только со start_date.
  function announceLaunch(startsInFuture: boolean | undefined, c: UiCampaign | undefined, otherwise: string) {
    setToast({
      msg: startsInFuture ? `Кампания активирована — запустится ${fmtDay(c?.startDate)}` : otherwise,
      type: "success",
    });
  }

  async function handleSubmit(id: UiCampaign["id"]) {
    if (await ops.submit(id)) setToast({ msg: "Кампания отправлена на запуск", type: "success" });
  }

  async function handleApprove(c: UiCampaign) {
    const res = await ops.approve(c);
    if (res.changed) announceLaunch(res.startsInFuture, c, "Кампания запущена");
  }

  async function handleSendBack(c: UiCampaign, reason: string) {
    if (await ops.sendBack(c, reason)) setToast({ msg: "Кампания возвращена на доработку", type: "info" });
  }

  async function handleRequestChange(c: UiCampaign, change: UiChangeRequest) {
    const asked = await ops.requestChange(c, change);
    if (asked) setToast({ msg: "Изменение отправлено на подтверждение", type: "success" });
    return asked;
  }

  async function handleDecideChange(c: UiCampaign, change: UiChange, decision: ChangeDecision) {
    if (!(await ops.decideChange(c, change, decision))) return;
    setToast({
      approve: { msg: "Изменение подтверждено и уже действует", type: "success" } as const,
      reject: { msg: "Изменение отклонено", type: "info" } as const,
      withdraw: { msg: "Запрос отозван", type: "info" } as const,
    }[decision.kind]);
  }

  async function handleDelete(id: UiCampaign["id"]) {
    const ok = await ops.remove(id);
    if (!ok) return;
    setSelectedId(null);
    setToast({ msg: "Кампания удалена", type: "info" });
  }

  async function handleArchive(id: UiCampaign["id"]) {
    const ok = await ops.archive(id);
    if (!ok) return;
    setSelectedId(null);
    setToast({ msg: "Кампания отправлена в архив", type: "info" });
  }

  const segName = (id: string) => segments.find(s => s.id === id)?.name || id;
  const mccName = (code: string) => mccCategories.find(m => m.code === code)?.name || code;

  return (
    <div style={{ display: "flex", gap: 20, height: "calc(100vh - 120px)" }}>

      {/* Left panel */}
      <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 16, minWidth: 0 }}>
        {/* Toolbar */}
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <div style={{ flex: 1, position: "relative" }}>
            <svg width="14" height="14" viewBox="0 0 14 14" fill="none" style={{ position: "absolute", left: 10, top: "50%", transform: "translateY(-50%)", pointerEvents: "none" }}>
              <circle cx="6" cy="6" r="4.5" stroke="#94a3b8" strokeWidth="1.5"/>
              <path d="M9.5 9.5l2.5 2.5" stroke="#94a3b8" strokeWidth="1.5" strokeLinecap="round"/>
            </svg>
            <input value={search} onChange={e => setSearch(e.target.value)} placeholder="Поиск кампаний…" style={{
              width: "100%", padding: "9px 12px 9px 32px", border: "1px solid #e2e8f0",
              borderRadius: 8, fontSize: 13, fontFamily: "inherit", outline: "none",
              background: "white", boxSizing: "border-box", color: "#0d1929",
            }} />
          </div>
          <label style={{
            display: "flex", alignItems: "center", gap: 6, fontSize: 12, fontWeight: 600,
            color: "#64748b", cursor: "pointer", whiteSpace: "nowrap", userSelect: "none",
          }}>
            <input type="checkbox" checked={!!ops.showArchived}
              onChange={e => ops.setShowArchived(e.target.checked)}
              style={{ accentColor: "oklch(0.55 0.18 230)", margin: 0 }} />
            Показать архив
          </label>
          {perms.campaigns_create && (
            <Button variant="primary" onClick={() => { setEditCampaign(null); setShowWizard(true); }}>
              <span style={{ fontSize: 16 }}>+</span> Новая кампания
            </Button>
          )}
        </div>

        {/* Status tabs */}
        <div style={{ display: "flex", gap: 4, background: "white", borderRadius: 10, padding: 4, border: "1px solid #e2e8f0" }}>
          {STATUS_FILTERS.map(f => (
            <button key={f.id} onClick={() => setFilter(f.id)} style={{
              flex: 1, padding: "7px 4px", borderRadius: 7, fontSize: 12, fontWeight: 600,
              border: "none", cursor: "pointer", transition: "all 0.15s",
              background: filter === f.id ? "oklch(0.55 0.18 230)" : "transparent",
              color: filter === f.id ? "white" : "#64748b",
            }}>{f.label} <span style={{ opacity: 0.7 }}>({campaigns.filter(c => inTab(c, f.id)).length})</span>
            </button>
          ))}
        </div>

        {/* Campaign cards */}
        <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: 10 }}>
          {filtered.length === 0 && (
            <div style={{ textAlign: "center", color: "#94a3b8", padding: 48, fontSize: 14 }}>Кампании не найдены</div>
          )}
          {filtered.map(c => (
            <CampaignCard key={c.id} campaign={c} selected={selected?.id === c.id}
              onClick={() => setSelectedId(c.id)} />
          ))}
        </div>
      </div>

      {/* Right detail panel */}
      {selected ? (
        <CampaignDetail
          key={selected.id} // подтверждение удаления/архива — только для этой кампании
          campaign={selected}
          onClose={() => setSelectedId(null)}
          onEdit={() => { setEditCampaign(selected); setShowWizard(true); }}
          onStatusChange={handleStatusChange}
          onSubmit={handleSubmit}
          onApprove={handleApprove}
          onSendBack={handleSendBack}
          onRequestChange={handleRequestChange}
          onDecideChange={handleDecideChange}
          onDelete={handleDelete}
          onArchive={handleArchive}
          currentUser={currentUser}
          segName={segName}
          mccName={mccName}
        />
      ) : (
        <div style={{
          width: 360, background: "white", borderRadius: 12, border: "1px solid #e2e8f0",
          display: "flex", alignItems: "center", justifyContent: "center",
          color: "#94a3b8", fontSize: 14, flexDirection: "column", gap: 12,
        }}>
          <svg width="40" height="40" viewBox="0 0 40 40" fill="none">
            <rect x="6" y="8" width="28" height="24" rx="4" stroke="#e2e8f0" strokeWidth="2"/>
            <path d="M12 16h16M12 22h10" stroke="#e2e8f0" strokeWidth="2" strokeLinecap="round"/>
          </svg>
          <span>Выберите кампанию</span>
        </div>
      )}

      {/* Wizard Modal */}
      {showWizard && (
        <CampaignWizard
          variant={wizardVariant || "steps"}
          initial={editCampaign}
          isLive={isLive}
          onSave={handleSaveCampaign}
          onClose={() => { setShowWizard(false); setEditCampaign(null); }}
        />
      )}

      {toast && <Toast message={toast.msg} type={toast.type} onClose={() => setToast(null)} />}
    </div>
  );
}

// ── Badges ────────────────────────────────────────────────────────────────────
function Badge({ background, color, children }: { background: string; color: string; children: ReactNode }) {
  return (
    <span style={{
      display: "inline-flex", alignItems: "center", padding: "3px 10px", borderRadius: 20,
      fontSize: 12, fontWeight: 600, background, color,
    }}>{children}</span>
  );
}

/** Статус кампании и то, чего в нём не видно: архив (B24), ожидание запуска. */
function CampaignBadges({ campaign: c }: { campaign: UiCampaign }) {
  return (
    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
      <StatusBadge status={c.status} />
      {awaitsLaunch(c) && <Badge background="#ffedd5" color="#c2410c">Ждёт запуска</Badge>}
      {pendingChange(c) && <Badge background="#ffedd5" color="#c2410c">Ждёт решения</Badge>}
      {offersStopped(c) && <Badge background="#ffedd5" color="#c2410c">Бюджет на исходе</Badge>}
      {c.archivedAt && <Badge background="#e2e8f0" color="#475569">В архиве</Badge>}
    </div>
  );
}

// ── Campaign Card ─────────────────────────────────────────────────────────────
function CampaignCard({ campaign: c, selected, onClick }: {
  campaign: UiCampaign; selected: boolean; onClick: () => void;
}) {
  const effect = effectSummary(c.effect);
  return (
    <div onClick={onClick} style={{
      background: "white", borderRadius: 10, padding: "16px 18px",
      border: selected ? "2px solid oklch(0.65 0.18 230)" : "1px solid #e8edf4",
      cursor: "pointer", transition: "all 0.15s",
      boxShadow: selected ? "0 0 0 3px oklch(0.85 0.08 230)" : "0 1px 3px rgba(0,0,0,0.04)",
      opacity: c.archivedAt ? 0.75 : 1,
    }}>
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between", marginBottom: 10 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontWeight: 700, fontSize: 14, color: "#0d1929", marginBottom: 4, textWrap: "balance" }}>{c.name}</div>
          <CampaignBadges campaign={c} />
        </div>
        <div style={{ textAlign: "right", flexShrink: 0, marginLeft: 12 }}>
          <div style={{ fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, fontSize: 18, color: "oklch(0.45 0.18 160)" }}>{c.cashbackRate}%</div>
          <div style={{ fontSize: 11, color: "#94a3b8" }}>кэшбэк</div>
        </div>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr 1fr", gap: 8, fontSize: 12 }}>
        <div>
          <div style={{ color: "#94a3b8", marginBottom: 1 }}>Охват</div>
          <div style={{ fontWeight: 600, color: "#374151" }}>{fmt(c.reach)}</div>
        </div>
        <div>
          <div style={{ color: "#94a3b8", marginBottom: 1 }}>Расход</div>
          <div style={{ fontWeight: 600, color: "#374151" }}>{fmtRubShort(c.spent)}</div>
        </div>
        <div>
          <div style={{ color: "#94a3b8", marginBottom: 1 }}>Эффект</div>
          <div title={effect.hint} style={{ fontWeight: 600, color: effect.proven ? "oklch(0.45 0.18 160)" : "#374151" }}>{effect.text}</div>
        </div>
      </div>
      {c.status === "active" && (
        <div style={{ marginTop: 10 }}>
          <ProgressBar value={c.spent} max={c.budget} color="oklch(0.65 0.18 230)" height={4} />
        </div>
      )}
    </div>
  );
}

// ── Campaign Detail Panel ─────────────────────────────────────────────────────
function DetailRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", padding: "10px 0", borderBottom: "1px solid #f8fafc" }}>
      <span style={{ fontSize: 13, color: "#8896a8" }}>{label}</span>
      <span style={{ fontSize: 13, fontWeight: 600, color: "#0d1929", textAlign: "right", maxWidth: "60%" }}>{value}</span>
    </div>
  );
}

/** Сколько покупок добавил кэшбэк: клиенты с предложениями против контрольной группы. */
function CampaignEffectBlock({ campaign: c }: { campaign: UiCampaign }) {
  const e = c.effect;
  const share = c.controlShare ?? 0;
  if (c.status === "draft") {
    return <DetailRow label="Контрольная группа" value={share > 0 ? `${share}% клиентов` : "нет — эффект не измеряется"} />;
  }
  const { text, hint, proven } = effectSummary(e);
  const measured = e != null && e.extra !== null && e.extraLow !== null && e.extraHigh !== null;
  return (
    <div data-testid="campaign-effect" style={{ padding: "14px 0", borderBottom: "1px solid #f8fafc" }}>
      <div style={{ display: "flex", justifyContent: "space-between", fontSize: 13, marginBottom: 6 }}>
        <span style={{ color: "#8896a8" }}>Эффект кэшбэка</span>
        <span style={{ fontWeight: 700, color: proven ? "oklch(0.45 0.18 160)" : "#0d1929" }}>{text}</span>
      </div>
      <div style={{ fontSize: 12, color: "#64748b", lineHeight: 1.5 }}>
        {!measured ? <>{hint}.</> : <>
          Дополнительных покупок на {fmtRubSigned(e.extra!)} (с вероятностью 95% — от {fmtRubSigned(e.extraLow!)} до {fmtRubSigned(e.extraHigh!)}).
          {" "}В среднем клиент с предложениями потратил {fmtRubSigned(e.offeredAvg ?? 0, true)}, без них — {fmtRubSigned(e.controlAvg ?? 0, true)}.
          {e.breakEvenPct !== null && (e.breakEvenPct <= 100
            ? <> Кэшбэк окупается, если банк зарабатывает на покупке больше {e.breakEvenPct.toLocaleString("ru")}%.</>
            : <> Кэшбэка выплачено больше, чем добавилось покупок: кампания не окупается.</>)}
          {e.state === "unclear" && <> Это в пределах погрешности: добавил ли кэшбэк покупки, пока не ясно.</>}
        </>}
        {share > 0 && <> Контрольная группа — {share}% клиентов.</>}
      </div>
    </div>
  );
}

/** Чего кампания ждёт от сотрудников. */
function Notice({ testId, children }: { testId: string; children: ReactNode }) {
  return (
    <div data-testid={testId} style={{
      margin: "14px 0 4px", padding: "12px 14px", borderRadius: 10, fontSize: 13, lineHeight: 1.5,
      background: "#fff7ed", border: "1px solid #fed7aa", color: "#7c2d12",
    }}>{children}</div>
  );
}

/** Черновик запускают вдвоём: кто отправил, чего он ждёт или почему вернули. */
function LaunchNote({ campaign: c, own, canApprove }: {
  campaign: UiCampaign; own: boolean; canApprove: boolean;
}) {
  const l = c.launch;
  const waiting = awaitsLaunch(c);
  if (!waiting && !(c.status === "draft" && l?.returnReason)) return null;
  return (
    <Notice testId="campaign-launch">
      {waiting ? <>
        <strong>Ждёт запуска.</strong> На запуск отправлено {fmtMoment(l!.submittedAt!)}
        {l!.submittedByName && <> — {l!.submittedByName}</>}.{" "}
        {own ? "Подтвердить запуск должен другой сотрудник."
          : canApprove ? "Проверьте условия и запустите или верните на доработку."
          : "Подтвердит сотрудник с правом запуска."}
      </> : <><strong>Вернули на доработку:</strong> {l!.returnReason}</>}
    </Notice>
  );
}

/** Бюджет и срок запущенной кампании тоже меняют вдвоём: что просят или почему отказали. */
function ChangeNote({ campaign: c, own, canApprove }: {
  campaign: UiCampaign; own: boolean; canApprove: boolean;
}) {
  const latest = isRunning(c) ? c.changes?.[0] : undefined;
  if (latest?.status !== "pending" && latest?.status !== "rejected") return null;
  return (
    <Notice testId="campaign-change">
      {latest.status === "rejected" ? <>
        <strong>Изменение отклонено:</strong> {latest.reason} (просили: {changeSummary(latest)})
      </> : <>
        <strong>Ждёт решения:</strong> {changeSummary(latest)}. Отправлено {fmtMoment(latest.requestedAt)}
        {latest.requestedByName && <> — {latest.requestedByName}</>}.{" "}
        {own ? "Подтвердить должен другой сотрудник."
          : canApprove ? "Подтвердите или отклоните с причиной."
          : "Решит сотрудник с правом запуска."}
      </>}
    </Notice>
  );
}

/** Больше бюджета, позже конец или то и другое. */
function ChangeForm({ campaign: c, onSend, onCancel }: {
  campaign: UiCampaign; onSend: (change: UiChangeRequest) => Promise<boolean>; onCancel: () => void;
}) {
  const [budget, setBudget] = useState(String(c.budget));
  const [endDate, setEndDate] = useState(c.endDate);
  const [busy, setBusy] = useState(false);
  const amount = Number(budget);
  const problem = !budget || amount < c.budget ? "Бюджет можно только увеличить"
    : !endDate || endDate < c.endDate ? "Срок можно только продлить" : null;
  const change: UiChangeRequest = {
    ...(amount > c.budget ? { budget: amount } : {}),
    ...(endDate > c.endDate ? { endDate } : {}),
  };

  async function send() {
    setBusy(true);
    try { if (await onSend(change)) onCancel(); } finally { setBusy(false); }
  }

  return (
    <div data-testid="campaign-change-form" style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <Input label="Новый бюджет" type="number" prefix="₽" value={budget} onChange={setBudget} />
      <Input label="Новая дата окончания" type="date" value={endDate} onChange={setEndDate} />
      <div style={{ fontSize: 12, color: problem ? "#dc2626" : "#8896a8" }}>
        {problem ?? "Подтвердит другой сотрудник. До этого кампания работает как сейчас."}
      </div>
      <div style={{ display: "flex", gap: 8 }}>
        <Button variant="primary" style={{ flex: 1 }} onClick={send}
          disabled={busy || !!problem || !Object.keys(change).length}>На подтверждение</Button>
        <Button variant="ghost" onClick={onCancel}>Отмена</Button>
      </div>
    </div>
  );
}

/** Решение по чужому черновику или запросу: согласиться или отказать с причиной. */
function Decision({ approve, refuse, refuseWith, ask, onApprove, onRefuse }: {
  approve: string; refuse: string; refuseWith: string; ask: string;
  onApprove: () => Promise<void>; onRefuse: (reason: string) => Promise<void>;
}) {
  const [returning, setReturning] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); } finally { setBusy(false); }
  }

  if (!returning) {
    return (
      <div style={{ display: "flex", gap: 8 }}>
        <Button variant="success" style={{ flex: 1 }} disabled={busy} onClick={() => run(onApprove)}>{approve}</Button>
        <Button variant="secondary" style={{ flex: 1 }} disabled={busy} onClick={() => setReturning(true)}>{refuse}</Button>
      </div>
    );
  }
  return (
    <>
      <textarea value={reason} aria-label={ask} placeholder={ask} maxLength={500} rows={3}
        autoFocus onChange={e => setReason(e.target.value)} style={{
          width: "100%", boxSizing: "border-box", padding: "9px 12px", resize: "vertical",
          border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 13, fontFamily: "inherit",
          outline: "none", color: "#0d1929", background: "white",
        }} />
      <div style={{ display: "flex", gap: 8 }}>
        <Button variant="danger" style={{ flex: 1 }} disabled={busy || !reason.trim()}
          onClick={() => run(() => onRefuse(reason.trim()))}>{refuseWith}</Button>
        <Button variant="ghost" onClick={() => setReturning(false)}>Отмена</Button>
      </div>
    </>
  );
}

interface CampaignDetailProps {
  campaign: UiCampaign;
  onClose: () => void;
  onEdit: () => void;
  onStatusChange: (id: UiCampaign["id"], newStatus: UiCampaign["status"]) => void;
  onSubmit: (id: UiCampaign["id"]) => void;
  onApprove: (campaign: UiCampaign) => Promise<void>;
  onSendBack: (campaign: UiCampaign, reason: string) => Promise<void>;
  onRequestChange: (campaign: UiCampaign, change: UiChangeRequest) => Promise<boolean>;
  onDecideChange: (campaign: UiCampaign, change: UiChange, decision: ChangeDecision) => Promise<void>;
  onDelete: (id: UiCampaign["id"]) => void;
  onArchive: (id: UiCampaign["id"]) => void;
  currentUser: CurrentUser;
  segName: (id: string) => string;
  mccName: (code: string) => string;
}

function CampaignDetail({
  campaign: c, onClose, onEdit, onStatusChange, onSubmit, onApprove, onSendBack,
  onRequestChange, onDecideChange, onDelete, onArchive, currentUser, segName, mccName,
}: CampaignDetailProps) {
  const [confirm, setConfirm] = useState<"delete" | "archive" | null>(null);
  const [changing, setChanging] = useState(false);
  const { perms } = currentUser;
  const archived = !!c.archivedAt;
  // Условия запущенной кампании не меняются; архивная не меняется вовсе.
  const canEditFields = !archived && c.status === "draft";
  // Свою кампанию — созданную или отправленную — запускает другой, даже если
  // это администратор.
  const own = c.createdBy === currentUser.id || c.launch?.submittedBy === currentUser.id;
  const canApprove = perms.campaigns_approve && !own;
  const change = pendingChange(c);
  const ownChange = change?.requestedBy === currentUser.id;
  const canDecideChange = !!change && perms.campaigns_approve && !ownChange;
  // B24 (право campaigns_delete): удалить можно только черновик без истории;
  // журнал начислений не удаляется — приостановленную или завершённую
  // кампанию отправляют в архив. ACTIVE — сначала пауза.
  const canDelete = perms.campaigns_delete && !archived && c.status === "draft" && !hasHistory(c);
  const canArchive = perms.campaigns_delete && !archived
    && (c.status === "paused" || c.status === "completed");
  const lifecycleHint = !perms.campaigns_delete || archived || canDelete || canArchive ? null
    : c.status === "active"
      ? "Отправить в архив можно после паузы или завершения"
      : "У черновика уже есть история — удалить его нельзя";

  return (
    <div style={{ width: 360, display: "flex", flexDirection: "column", background: "white", borderRadius: 12, border: "1px solid #e2e8f0", overflow: "hidden", flexShrink: 0 }}>
      {/* Header */}
      <div style={{ padding: "18px 20px", borderBottom: "1px solid #f1f5f9", background: "linear-gradient(135deg, #f8fafc, #f0f7ff)" }}>
        <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between" }}>
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: 15, fontWeight: 700, color: "#0d1929", marginBottom: 8, textWrap: "balance" }}>{c.name}</div>
            <CampaignBadges campaign={c} />
          </div>
          <button onClick={onClose} style={{ background: "none", border: "none", cursor: "pointer", color: "#94a3b8", fontSize: 18, padding: "0 0 0 8px" }}>×</button>
        </div>
      </div>

      {/* Body */}
      <div style={{ flex: 1, overflowY: "auto", padding: "0 20px" }}>
        {!archived && <LaunchNote campaign={c} own={own} canApprove={canApprove} />}
        <ChangeNote campaign={c} own={ownChange} canApprove={perms.campaigns_approve} />
        <DetailRow label="Ставка кэшбэка" value={<span style={{ color: "oklch(0.45 0.18 160)", fontFamily: "'JetBrains Mono', monospace", fontSize: 16 }}>{c.cashbackRate}%</span>} />
        <DetailRow label="Период" value={`${c.startDate} — ${c.endDate}`} />
        <DetailRow label="Охват" value={fmt(c.reach) + " клиентов"} />
        <DetailRow label="Бюджет" value={fmtRubShort(c.budget)} />
        <DetailRow label="Израсходовано" value={<><span style={{ fontFamily: "'JetBrains Mono', monospace" }}>{fmtRubShort(c.spent)}</span> ({spentPct(c)}%)</>} />
        <DetailRow label="Дневной лимит" value={fmtRubShort(c.dailyLimit)} />
        <DetailRow label="Потолок кэшбэка" value={capsSummary(c)} />
        <DetailRow label="Мин. сумма транзакции" value={`₽${c.minTxAmount.toLocaleString("ru")}`} />
        <DetailRow label="CTR" value={c.ctr > 0 ? c.ctr + "%" : "—"} />
        <DetailRow label="Сегменты" value={c.segments.map(segName).join(", ")} />
        <DetailRow label="Категории MCC" value={c.categories.map(mccName).join(", ")} />
        {c.launch?.author && <DetailRow label="Автор" value={c.launch.author} />}
        {c.launch?.approvedAt && (
          <DetailRow label="Запуск подтверждён" value={[c.launch.approvedByName, fmtMoment(c.launch.approvedAt)].filter(Boolean).join(", ")} />
        )}
        {c.changes?.filter(ch => ch.status === "approved").map(ch => (
          <DetailRow key={ch.id} label={`Изменено ${new Date(ch.decidedAt!).toLocaleDateString("ru")}`}
            value={[changeSummary(ch), ch.decidedByName].filter(Boolean).join(" — ")} />
        ))}
        {c.archivedAt && <DetailRow label="В архиве с" value={new Date(c.archivedAt).toLocaleDateString("ru")} />}

        <CampaignEffectBlock campaign={c} />

        {/* Budget progress */}
        <div style={{ padding: "14px 0", borderBottom: "1px solid #f8fafc" }}>
          <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 8, fontSize: 12, color: "#64748b" }}>
            <span>Освоение бюджета</span>
            <span style={{ fontFamily: "'JetBrains Mono', monospace" }}>{spentPct(c)}%</span>
          </div>
          <ProgressBar value={c.spent} max={c.budget} color="oklch(0.65 0.18 230)" height={8} />
          {offersStopped(c) && (
            <div data-testid="campaign-offers-stopped" style={{ marginTop: 8, fontSize: 12, lineHeight: 1.5, color: "#7c2d12" }}>
              Новых предложений больше нет: последние 10% бюджета — для клиентов, которые уже приняли предложение. Они появятся снова, если пополнить бюджет.
            </div>
          )}
        </div>
      </div>

      {/* Actions — у архивной кампании их нет (статус больше не меняется) */}
      {!archived && (perms.campaigns_edit || perms.campaigns_delete || canDecideChange || (canApprove && awaitsLaunch(c))) && (
        <div style={{ padding: "14px 20px", borderTop: "1px solid #f1f5f9", display: "flex", flexDirection: "column", gap: 8 }}>
          {canApprove && awaitsLaunch(c) && (
            <Decision approve="Запустить" refuse="Вернуть" refuseWith="Вернуть на доработку" ask="Что исправить"
              onApprove={() => onApprove(c)} onRefuse={reason => onSendBack(c, reason)} />
          )}
          {canDecideChange && (
            <Decision approve="Подтвердить" refuse="Отклонить" refuseWith="Отклонить изменение" ask="Почему отклоняете"
              onApprove={() => onDecideChange(c, change, { kind: "approve" })}
              onRefuse={reason => onDecideChange(c, change, { kind: "reject", reason })} />
          )}
          {perms.campaigns_edit && changing && (
            <ChangeForm campaign={c} onSend={asked => onRequestChange(c, asked)} onCancel={() => setChanging(false)} />
          )}
          {perms.campaigns_edit && !changing && (
            <div style={{ display: "flex", gap: 8 }}>
              {isRunning(c) ? (change
                ? !canDecideChange && <Button variant="secondary" style={{ flex: 1 }} onClick={() => onDecideChange(c, change, { kind: "withdraw" })}>Отозвать запрос</Button>
                : <Button variant="primary" style={{ flex: 1 }} onClick={() => setChanging(true)}>Бюджет и срок</Button>
              ) : <Button
                variant="primary" style={{ flex: 1 }}
                disabled={!canEditFields}
                title={!canEditFields ? "Редактируются только черновики — условия запущенной кампании не меняются"
                  : awaitsLaunch(c) ? "После правки черновик нужно будет отправить на запуск снова" : undefined}
                onClick={() => { if (canEditFields) onEdit(); }}
              >Редактировать</Button>}
              {c.status === "active" && <Button variant="secondary" onClick={() => onStatusChange(c.id, "paused")}>⏸</Button>}
              {c.status === "paused" && <Button variant="success" onClick={() => onStatusChange(c.id, "active")}>▶</Button>}
              {c.status === "draft" && !awaitsLaunch(c) && <Button variant="success" style={{ flex: 1 }} onClick={() => onSubmit(c.id)}>На запуск</Button>}
            </div>
          )}
          {(canDelete || canArchive) && (
            confirm ? (
              <div style={{ display: "flex", gap: 8 }}>
                {confirm === "delete"
                  ? <Button variant="danger" style={{ flex: 1 }} onClick={() => onDelete(c.id)}>Подтвердить удаление</Button>
                  : <Button variant="secondary" style={{ flex: 1 }} onClick={() => onArchive(c.id)}>Подтвердить архивацию</Button>}
                <Button variant="ghost" onClick={() => setConfirm(null)}>Отмена</Button>
              </div>
            ) : canDelete ? (
              <Button variant="ghost" onClick={() => setConfirm("delete")} style={{ color: "#ef4444", width: "100%" }}>Удалить кампанию</Button>
            ) : (
              <Button variant="ghost" onClick={() => setConfirm("archive")} style={{ width: "100%" }}>В архив</Button>
            )
          )}
          {lifecycleHint && (
            <div style={{ fontSize: 12, color: "#94a3b8", textAlign: "center" }}>{lifecycleHint}</div>
          )}
        </div>
      )}
    </div>
  );
}

// ── Campaign Wizard ─────────────────────────────────────────────────────────────
const WIZARD_STEPS = [
  { id: "basics",     label: "Основные параметры",    short: "Основные" },
  { id: "audience",   label: "Целевая аудитория",     short: "Аудитория" },
  { id: "categories", label: "Категории кэшбэка",     short: "Категории" },
  { id: "budget",     label: "Бюджетирование",        short: "Бюджет" },
  { id: "review",     label: "Ревью и запуск",        short: "Ревью" },
];

/** Охват в мастере: null — ещё не посчитан. */
interface Reach {
  clients: number | null;
  estimate: AudienceEstimate | null;
  counting: boolean;
  failed: boolean;
  retry: () => void;
}

const reachValue = (r: Reach) => (r.failed || r.clients === null ? "—" : fmt(r.clients));

/** Почему предложение получат не все клиенты выбранных сегментов. */
function reachLosses(e: AudienceEstimate): string {
  const count = (n: number) => n.toLocaleString("ru");
  return [
    e.without_consent > 0 && `нет согласия — ${count(e.without_consent)}`,
    e.outside_rfm > 0 && `вне RFM-фильтра — ${count(e.outside_rfm)}`,
    e.opted_out > 0 && `отказались от этих категорий — ${count(e.opted_out)}`,
    e.in_control > 0 && `контрольная группа — ${count(e.in_control)}`,
  ].filter(Boolean).join(", ");
}

/** Потолок кэшбэка одной строкой — карточка и проверка перед запуском. */
function capsSummary(c: Pick<CampaignForm, "maxPerPurchase" | "maxPerMonth">): string {
  return [
    c.maxPerPurchase != null && `${fmtRub(c.maxPerPurchase)} за покупку`,
    c.maxPerMonth != null && `${fmtRub(c.maxPerMonth)} на клиента в месяц`,
  ].filter(Boolean).join(", ") || "нет";
}

/** Стейт мастера: форма кампании с обязательными полями визарда. */
type WizardForm = CampaignForm
  & Required<Pick<CampaignForm, "rfmMin" | "rfmMax" | "minTxAmounts" | "autoPause" | "controlShare">>;

const EMPTY_FORM: WizardForm = {
  name: "", startDate: "", endDate: "", cashbackRate: 5,
  segments: [], rfmMin: 1, rfmMax: 5, controlShare: 10,
  categories: [], minTxAmounts: {},
  budget: 1000000, dailyLimit: 50000, autoPause: true,
  status: "draft", reach: 0, minTxAmount: 500,
};

interface StepProps {
  form: WizardForm;
  setField: <K extends keyof WizardForm>(key: K, val: WizardForm[K]) => void;
}

function CampaignWizard({ variant, initial, isLive, onSave, onClose }: {
  variant: "steps" | "vertical";
  initial: UiCampaign | null;
  isLive: boolean;
  onSave: (data: CampaignForm, submit: boolean) => Promise<boolean>;
  onClose: () => void;
}) {
  const [step, setStep] = useState(0);
  const [form, setForm] = useState<WizardForm>(initial ? {
    ...EMPTY_FORM, ...initial,
    rfmMin: initial.rfmMin ?? EMPTY_FORM.rfmMin,
    rfmMax: initial.rfmMax ?? EMPTY_FORM.rfmMax,
    controlShare: initial.controlShare ?? 0,
    // Фаза 22: предпочитаем per-категорийные суммы из API; фолбэк — плоское
    // значение на каждую категорию (демо/легаси-кампании).
    minTxAmounts: Object.fromEntries(initial.categories.map(
      c => [c, initial.minTxAmounts?.[c] ?? initial.minTxAmount])),
  } : EMPTY_FORM);
  // Защита от двойной отправки: state блокирует кнопки после ре-рендера,
  // ref — синхронно, ещё до него (второй клик двойного клика).
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);
  const { segments, mccCategories } = useReferenceData();

  const setField: StepProps["setField"] = (key, val) => setForm(f => ({ ...f, [key]: val }));

  // В live охват считает сервер; в демо считать не по чему — размер сегментов.
  const audience = useAudienceEstimate(form, isLive);
  const demoReach = segments
    .filter(s => form.segments.includes(s.id))
    .reduce((sum, s) => sum + s.count, 0);
  const noSegments = form.segments.length === 0;
  const reach: Reach = {
    clients: noSegments ? 0 : isLive ? audience.estimate?.estimated_users ?? null
      : Math.round(demoReach * (1 - form.controlShare / 100)),
    estimate: isLive && !noSegments ? audience.estimate : null,
    counting: isLive && !noSegments && audience.counting,
    failed: isLive && !noSegments && audience.failed,
    retry: audience.retry,
  };

  // Взаимные ограничения полей: бэкенд отвергает такие кампании (422), а в
  // демо-режиме их некому проверить. Причина показывается рядом с «Далее».
  const stepError = [
    form.startDate && form.endDate && form.endDate < form.startDate
      ? "Дата окончания раньше даты начала" : null,
    form.rfmMin > form.rfmMax ? "Квантиль «от» больше квантиля «до»" : null,
    null,
    form.dailyLimit > form.budget ? "Дневной лимит больше общего бюджета"
      : form.maxPerPurchase === 0 || form.maxPerMonth === 0
        ? "Потолок кэшбэка должен быть больше нуля"
      : form.maxPerPurchase != null && form.maxPerMonth != null && form.maxPerPurchase > form.maxPerMonth
        ? "Потолок за покупку больше потолка в месяц" : null,
    null,
  ][step];

  const canNext = !stepError && [
    form.name && form.startDate && form.endDate && form.cashbackRate > 0,
    form.segments.length > 0,
    form.categories.length > 0,
    form.budget > 0 && form.dailyLimit > 0,
    true,
  ][step];

  async function handleSave(submit: boolean) {
    if (savingRef.current) return;
    savingRef.current = true;
    setSaving(true);
    const minTx = Object.values(form.minTxAmounts)[0] || 500;
    let saved = false;
    try {
      saved = await onSave({
        ...(initial || {}),
        ...form,
        reach: reach.clients ?? 0,
        minTxAmount: minTx,
      }, submit);
    } finally {
      // После успеха визард закрывается; после ошибки — даём повторить.
      if (!saved) {
        savingRef.current = false;
        setSaving(false);
      }
    }
  }

  const isVertical = variant === "vertical";

  return (
    <div style={{
      position: "fixed", inset: 0, background: "rgba(0,0,0,0.5)",
      display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000,
    }}>
      <div style={{
        background: "white", borderRadius: 16,
        width: isVertical ? 720 : 820,
        maxHeight: "90vh", display: "flex", flexDirection: "column",
        boxShadow: "0 24px 64px rgba(0,0,0,0.2)", overflow: "hidden",
      }}>
        {/* Wizard Header */}
        <div style={{
          background: "linear-gradient(135deg, #0d1929, #0f2040)",
          padding: "20px 28px", display: "flex", alignItems: "center", gap: 16,
        }}>
          <div style={{ flex: 1 }}>
            <div style={{ color: "white", fontSize: 17, fontWeight: 700 }}>
              {initial ? "Редактировать кампанию" : "Новая кампания"}
            </div>
            <div style={{ color: "rgba(255,255,255,0.5)", fontSize: 12, marginTop: 2 }}>
              Шаг {step + 1} из {WIZARD_STEPS.length} — {WIZARD_STEPS[step].label}
            </div>
          </div>
          <button onClick={onClose} style={{ background: "rgba(255,255,255,0.1)", border: "none", color: "white", borderRadius: 8, width: 32, height: 32, cursor: "pointer", fontSize: 18 }}>×</button>
        </div>

        {/* Step Indicators */}
        <div style={{
          display: "flex", background: "#f8fafc", borderBottom: "1px solid #e8edf4",
          padding: "0 20px",
        }}>
          {WIZARD_STEPS.map((s, i) => {
            const done = i < step;
            const active = i === step;
            return (
              <button key={s.id} onClick={() => { if (done) setStep(i); }} style={{
                flex: 1, padding: "13px 8px", display: "flex", flexDirection: "column", alignItems: "center", gap: 4,
                background: "none", border: "none",
                borderBottom: active ? "2px solid oklch(0.55 0.18 230)" : "2px solid transparent",
                cursor: done ? "pointer" : "default",
                opacity: !done && !active ? 0.5 : 1,
                transition: "all 0.15s",
              }}>
                <div style={{
                  width: 24, height: 24, borderRadius: "50%", fontSize: 11, fontWeight: 700,
                  display: "flex", alignItems: "center", justifyContent: "center",
                  background: done ? "oklch(0.65 0.18 160)" : active ? "oklch(0.55 0.18 230)" : "#e2e8f0",
                  color: done || active ? "white" : "#94a3b8",
                }}>{done ? "✓" : i + 1}</div>
                <span style={{ fontSize: 11, fontWeight: 600, color: active ? "oklch(0.45 0.18 230)" : done ? "#16a34a" : "#94a3b8" }}>{s.short}</span>
              </button>
            );
          })}
        </div>

        {/* Step Content */}
        <div style={{ flex: 1, overflowY: "auto", padding: "28px 32px" }}>
          {step === 0 && <StepBasics form={form} setField={setField} />}
          {step === 1 && <StepAudience form={form} setField={setField} segments={segments} reach={reach} />}
          {step === 2 && <StepCategories form={form} setField={setField} categories={mccCategories} />}
          {step === 3 && <StepBudget form={form} setField={setField} />}
          {step === 4 && <StepReview form={form} segments={segments} categories={mccCategories} reach={reach} onJump={i => setStep(i)} />}
        </div>

        {/* Footer Nav */}
        <div style={{ padding: "16px 32px", borderTop: "1px solid #f1f5f9", display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <Button variant="secondary" onClick={() => step === 0 ? onClose() : setStep(s => s - 1)}>
            {step === 0 ? "Отмена" : "← Назад"}
          </Button>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            {stepError && (
              <span style={{ fontSize: 12, fontWeight: 600, color: "#dc2626" }}>{stepError}</span>
            )}
            {step === 4 && (
              <Button variant="secondary" disabled={saving} onClick={() => handleSave(false)}>Сохранить черновик</Button>
            )}
            {step < 4 ? (
              <Button variant="primary" disabled={!canNext} onClick={() => setStep(s => s + 1)}>
                Далее →
              </Button>
            ) : (
              <Button variant="success" disabled={saving} onClick={() => handleSave(true)}>
                <Icon name="rocket" size={15} color="white" /> Отправить на запуск
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Step 1: Basics ─────────────────────────────────────────────────────────────
function StepBasics({ form, setField }: StepProps) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      <Input label="Название кампании" value={form.name} onChange={v => setField("name", v)} placeholder="Например: Летний кэшбэк — Супермаркеты" required />
      <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 16 }}>
        <Input label="Дата начала" type="date" value={form.startDate} onChange={v => setField("startDate", v)} required />
        <Input label="Дата окончания" type="date" value={form.endDate} onChange={v => setField("endDate", v)} required />
      </div>
      <div>
        <label style={{ fontSize: 12, fontWeight: 600, color: "#374151", display: "block", marginBottom: 8 }}>
          Ставка кэшбэка: <span style={{ color: "oklch(0.45 0.18 160)", fontFamily: "'JetBrains Mono', monospace", fontSize: 16 }}>{form.cashbackRate}%</span>
        </label>
        <input type="range" min={1} max={30} step={0.5} value={form.cashbackRate}
          onChange={e => setField("cashbackRate", parseFloat(e.target.value))}
          style={{ width: "100%", accentColor: "oklch(0.55 0.18 230)", height: 4 }} />
        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: "#94a3b8", marginTop: 4 }}>
          <span>1%</span><span>15%</span><span>30%</span>
        </div>
      </div>
      <div style={{ background: "#f0f7ff", borderRadius: 10, padding: "14px 16px", fontSize: 13, color: "#374151" }}>
        <strong>Рекомендация:</strong> Средняя ставка по рынку — 5–7%. Ставка выше 15% существенно увеличивает стоимость программы.
      </div>
    </div>
  );
}

// ── Step 2: Audience ───────────────────────────────────────────────────────────
function StepAudience({ form, setField, segments, reach }: StepProps & {
  segments: SegmentOption[]; reach: Reach;
}) {
  const hasReach = !reach.failed && (reach.clients ?? 0) > 0;
  const losses = reach.estimate && reachLosses(reach.estimate);
  function toggleSegment(id: string) {
    const cur = form.segments;
    setField("segments", cur.includes(id) ? cur.filter(s => s !== id) : [...cur, id]);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      <div>
        <div style={{ fontSize: 13, fontWeight: 600, color: "#374151", marginBottom: 12 }}>Выберите сегменты аудитории</div>
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          {segments.map(seg => {
            const sel = form.segments.includes(seg.id);
            return (
              <div key={seg.id} onClick={() => toggleSegment(seg.id)} style={{
                display: "flex", alignItems: "center", gap: 12,
                padding: "12px 16px", borderRadius: 10,
                border: sel ? "2px solid oklch(0.65 0.18 230)" : "1px solid #e2e8f0",
                background: sel ? "oklch(0.97 0.03 230)" : "white",
                cursor: "pointer", transition: "all 0.15s",
              }}>
                <div style={{
                  width: 20, height: 20, borderRadius: 4, flexShrink: 0,
                  background: sel ? "oklch(0.55 0.18 230)" : "white",
                  border: sel ? "none" : "2px solid #cbd5e1",
                  display: "flex", alignItems: "center", justifyContent: "center",
                }}>
                  {sel && <svg width="12" height="12" viewBox="0 0 12 12"><path d="M2 6l3 3 5-5" stroke="white" strokeWidth="2" strokeLinecap="round"/></svg>}
                </div>
                <div style={{ flex: 1 }}>
                  <div style={{ fontWeight: 700, fontSize: 14, color: "#0d1929" }}>{seg.name}</div>
                  <div style={{ fontSize: 12, color: "#8896a8" }}>Клиентов: {fmt(seg.count)}</div>
                </div>
                <div style={{
                  background: sel ? "oklch(0.65 0.18 230)" : "#f1f5f9",
                  color: sel ? "white" : "#94a3b8",
                  borderRadius: 20, padding: "3px 10px", fontSize: 12, fontWeight: 600,
                }}>{fmt(seg.count)}</div>
              </div>
            );
          })}
        </div>
      </div>

      {/* RFM Filter */}
      <div style={{ background: "#f8fafc", borderRadius: 10, padding: 16 }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "#374151", marginBottom: 4 }}>RFM-фильтр (квантили)</div>
        <div style={{ fontSize: 12, color: "#8896a8", marginBottom: 12 }}>
          {form.rfmMin === 1 && form.rfmMax === 5
            ? "От 1 до 5 — без фильтра: участвуют и новые клиенты"
            : "Новые клиенты, у которых ещё нет квантиля, не участвуют"}
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 16 }}>
          <div>
            <label style={{ fontSize: 12, color: "#64748b", display: "block", marginBottom: 4 }}>Квантиль от: {form.rfmMin}</label>
            <input type="range" min={1} max={5} step={1} value={form.rfmMin}
              onChange={e => setField("rfmMin", parseInt(e.target.value))}
              style={{ width: "100%", accentColor: "oklch(0.55 0.18 230)" }} />
          </div>
          <div>
            <label style={{ fontSize: 12, color: "#64748b", display: "block", marginBottom: 4 }}>Квантиль до: {form.rfmMax}</label>
            <input type="range" min={1} max={5} step={1} value={form.rfmMax}
              onChange={e => setField("rfmMax", parseInt(e.target.value))}
              style={{ width: "100%", accentColor: "oklch(0.55 0.18 230)" }} />
          </div>
        </div>
      </div>

      {/* Control group */}
      <div style={{ background: "#f8fafc", borderRadius: 10, padding: 16 }}>
        <label htmlFor="control-share" style={{ fontSize: 13, fontWeight: 600, color: "#374151", display: "block", marginBottom: 4 }}>
          Контрольная группа: {form.controlShare}%
        </label>
        <div style={{ fontSize: 12, color: "#8896a8", marginBottom: 12 }}>
          {form.controlShare > 0
            ? "Эти клиенты, выбранные случайно, не получат предложений. Сравнив их траты с остальными, узнаем, сколько покупок добавил кэшбэк. После запуска долю не изменить"
            : "Предложения получат все подходящие клиенты — узнать, сколько покупок добавил кэшбэк, будет нельзя"}
        </div>
        <input id="control-share" type="range" min={0} max={50} step={5} value={form.controlShare}
          onChange={e => setField("controlShare", parseInt(e.target.value))}
          style={{ width: "100%", accentColor: "oklch(0.55 0.18 230)" }} />
      </div>

      {/* Reach preview */}
      <div style={{
        background: hasReach ? "linear-gradient(135deg, oklch(0.97 0.04 230), oklch(0.97 0.04 160))" : "#f8fafc",
        borderRadius: 12, padding: "16px 20px",
        border: "1px solid " + (hasReach ? "oklch(0.85 0.08 230)" : "#e2e8f0"),
        transition: "all 0.3s",
      }}>
        <div style={{ fontSize: 12, color: "#64748b", marginBottom: 4 }}>Предварительный охват аудитории</div>
        <div style={{ fontSize: 32, fontWeight: 700, fontFamily: "'JetBrains Mono', monospace", color: "oklch(0.45 0.18 230)" }}>
          <span data-testid="reach" style={{ opacity: reach.counting ? 0.45 : 1 }}>{reachValue(reach)}</span>
        </div>
        <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4 }}>
          {form.segments.length === 0 ? "Выберите хотя бы один сегмент"
            : reach.failed ? <>Не удалось посчитать охват. <button onClick={reach.retry} style={{
                background: "none", border: "none", padding: 0, cursor: "pointer", fontFamily: "inherit",
                fontSize: 12, fontWeight: 600, color: "oklch(0.55 0.18 230)",
              }}>Повторить</button></>
            : reach.estimate ? `клиентов смогут получить предложение из ${reach.estimate.in_segments.toLocaleString("ru")} в выбранных сегментах`
            : reach.counting ? "считаем…"
            : `клиентов в ${form.segments.length} сегмент(ах)`}
        </div>
        {!reach.failed && losses && (
          <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4 }}>Не получат: {losses}</div>
        )}
      </div>
    </div>
  );
}

// ── Step 3: Categories ─────────────────────────────────────────────────────────
/** Столько категорий мастер показывает сразу: справочник начинается с самых ходовых. */
const MAIN_CATEGORIES = 12;

function StepCategories({ form, setField, categories }: StepProps & { categories: MccOption[] }) {
  const [search, setSearch] = useState("");
  const [showAll, setShowAll] = useState(false);
  function toggleCat(code: string) {
    const cur = form.categories;
    if (cur.includes(code)) {
      setField("categories", cur.filter(c => c !== code));
      setField("minTxAmounts", Object.fromEntries(
        Object.entries(form.minTxAmounts).filter(([mcc]) => mcc !== code)));
    } else {
      setField("categories", [...cur, code]);
      setField("minTxAmounts", { ...form.minTxAmounts, [code]: 500 });
    }
  }
  // Выбранная категория видна всегда: иначе её не снять, а найти можно не догадаться.
  const filtered = search
    ? categories.filter(c => c.name.toLowerCase().includes(search.toLowerCase()) || c.code.includes(search))
    : categories.filter((c, i) => showAll || i < MAIN_CATEGORIES || form.categories.includes(c.code));
  const hidden = search ? 0 : categories.length - filtered.length;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      <input value={search} onChange={e => setSearch(e.target.value)} placeholder="Поиск по названию или коду MCC…" style={{
        padding: "9px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 13,
        fontFamily: "inherit", outline: "none", color: "#0d1929",
      }} />
      <div style={{ display: "grid", gridTemplateColumns: "repeat(3, 1fr)", gap: 8 }}>
        {filtered.map(cat => {
          const sel = form.categories.includes(cat.code);
          return (
            <div key={cat.code} onClick={() => toggleCat(cat.code)} style={{
              padding: "12px", borderRadius: 10,
              border: sel ? "2px solid oklch(0.65 0.18 230)" : "1px solid #e2e8f0",
              background: sel ? "oklch(0.97 0.03 230)" : "white",
              cursor: "pointer", transition: "all 0.15s",
              display: "flex", flexDirection: "column", alignItems: "center", gap: 6,
            }}>
              <Icon name={cat.icon} size={22} color="oklch(0.55 0.18 230)" />
              <span style={{ fontSize: 12, fontWeight: 600, color: "#374151", textAlign: "center" }}>{cat.name}</span>
              <span style={{ fontSize: 10, color: "#94a3b8", fontFamily: "'JetBrains Mono', monospace" }}>MCC {cat.code}</span>
            </div>
          );
        })}
      </div>
      {filtered.length === 0 && (
        <div style={{ fontSize: 13, color: "#64748b", textAlign: "center" }}>Ничего не найдено</div>
      )}
      {hidden > 0 && (
        <Button variant="secondary" size="sm" onClick={() => setShowAll(true)} style={{ alignSelf: "center" }}>
          Показать все категории ({categories.length})
        </Button>
      )}
      {form.categories.length > 0 && (
        <div style={{ background: "#f8fafc", borderRadius: 10, padding: 16 }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: "#374151", marginBottom: 12 }}>Мин. сумма транзакции по категориям</div>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {form.categories.map(code => {
              const cat = categories.find(c => c.code === code);
              return (
                <div key={code} style={{ display: "flex", alignItems: "center", gap: 12 }}>
                  <Icon name={cat?.icon} size={16} color="oklch(0.55 0.18 230)" />
                  <span style={{ fontSize: 13, flex: 1, color: "#374151" }}>{cat?.name}</span>
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <span style={{ fontSize: 13, color: "#94a3b8" }}>₽</span>
                    <input type="number" value={form.minTxAmounts[code] || 500} min={0}
                      onChange={e => setField("minTxAmounts", { ...form.minTxAmounts, [code]: parseInt(e.target.value) })}
                      style={{ width: 80, padding: "6px 8px", border: "1px solid #e2e8f0", borderRadius: 6, fontSize: 13, fontFamily: "inherit", textAlign: "right" }} />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

// ── Step 4: Budget ────────────────────────────────────────────────────────────
/** Необязательный предел: пустое поле — без предела. */
function CapInput({ id, label, value, onChange }: {
  id: string; label: string; value: number | null | undefined; onChange: (value: number | null) => void;
}) {
  return (
    <div style={{ flex: 1 }}>
      <label htmlFor={id} style={{ fontSize: 12, color: "#64748b", display: "block", marginBottom: 6 }}>{label}</label>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <input id={id} type="number" value={value ?? ""} min={1} step={100} placeholder="без предела"
          onChange={e => onChange(e.target.value === "" ? null : Math.max(0, parseInt(e.target.value)))}
          style={{ flex: 1, minWidth: 0, padding: "10px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 14, fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, color: "#0d1929", outline: "none" }} />
        <span style={{ fontSize: 13, color: "#64748b" }}>₽</span>
      </div>
    </div>
  );
}

function StepBudget({ form, setField }: StepProps) {
  const daysLeft = form.startDate && form.endDate
    ? Math.max(0, Math.ceil((Date.parse(form.endDate) - Date.parse(form.startDate)) / 86400000))
    : 0;
  const projectedSpend = form.dailyLimit * daysLeft;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20 }}>
      <div>
        <label style={{ fontSize: 12, fontWeight: 600, color: "#374151", display: "block", marginBottom: 8 }}>
          Общий бюджет кампании
        </label>
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <input type="number" value={form.budget} min={10000} step={10000}
            onChange={e => setField("budget", parseInt(e.target.value))}
            style={{ flex: 1, padding: "10px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 16, fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, color: "#0d1929", outline: "none" }} />
          <span style={{ fontSize: 13, color: "#64748b" }}>₽</span>
        </div>
        <input type="range" min={100000} max={10000000} step={100000} value={form.budget}
          onChange={e => setField("budget", parseInt(e.target.value))}
          style={{ width: "100%", marginTop: 8, accentColor: "oklch(0.55 0.18 230)" }} />
      </div>
      <div>
        <label style={{ fontSize: 12, fontWeight: 600, color: "#374151", display: "block", marginBottom: 8 }}>Дневной лимит</label>
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <input type="number" value={form.dailyLimit} min={1000} step={1000}
            onChange={e => setField("dailyLimit", parseInt(e.target.value))}
            style={{ flex: 1, padding: "10px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 16, fontFamily: "'JetBrains Mono', monospace", fontWeight: 700, color: "#0d1929", outline: "none" }} />
          <span style={{ fontSize: 13, color: "#64748b" }}>₽ / день</span>
        </div>
        <input type="range" min={10000} max={500000} step={10000} value={form.dailyLimit}
          onChange={e => setField("dailyLimit", parseInt(e.target.value))}
          style={{ width: "100%", marginTop: 8, accentColor: "oklch(0.55 0.18 230)" }} />
      </div>
      {/* Этап C (B22): дневной лимит всегда жёсткий — переключателя нет,
          auto_pause уходит в API как есть и поведения не меняет. */}
      <div style={{ padding: "12px 16px", background: "#f8fafc", borderRadius: 10 }}>
        <div style={{ fontSize: 13, fontWeight: 600, color: "#374151" }}>Дневной лимит не превышается</div>
        <div style={{ fontSize: 12, color: "#8896a8" }}>По достижении дневного лимита кампания не платит до конца суток (по Москве), со следующих суток — снова платит</div>
      </div>
      <div>
        <div style={{ fontSize: 12, fontWeight: 600, color: "#374151", marginBottom: 8 }}>Потолок кэшбэка</div>
        <div style={{ display: "flex", gap: 16 }}>
          <CapInput id="max-per-purchase" label="За одну покупку" value={form.maxPerPurchase}
            onChange={v => setField("maxPerPurchase", v)} />
          <CapInput id="max-per-month" label="На клиента в месяц" value={form.maxPerMonth}
            onChange={v => setField("maxPerMonth", v)} />
        </div>
        <div style={{ fontSize: 12, color: "#8896a8", marginTop: 8 }}>
          {form.rateTiers?.length ? "Покупка сверх потолка не отклоняется: за неё платят до предела."
            : form.maxPerPurchase
            ? `Кэшбэк растёт до покупки на ${fmtRub(Math.round(form.maxPerPurchase / form.cashbackRate * 100))}, дальше — ровно ${fmtRub(form.maxPerPurchase)}.`
            : `Без предела покупка на ${fmtRub(1000000)} принесёт клиенту ${fmtRub(10000 * form.cashbackRate)} кэшбэка.`}
        </div>
      </div>
      {daysLeft > 0 && (
        <div style={{ background: projectedSpend > form.budget ? "#fef2f2" : "#f0fdf4", borderRadius: 10, padding: "14px 16px", border: `1px solid ${projectedSpend > form.budget ? "#fca5a5" : "#86efac"}` }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: projectedSpend > form.budget ? "#dc2626" : "#16a34a", marginBottom: 4 }}>
            {projectedSpend > form.budget ? "⚠ Дневной лимит превышает бюджет" : "✓ Параметры бюджетирования корректны"}
          </div>
          <div style={{ fontSize: 12, color: "#64748b" }}>
            Длительность: {daysLeft} дн. · Прогноз расхода: {fmtRub(Math.min(projectedSpend, form.budget))} из {fmtRub(form.budget)}
          </div>
        </div>
      )}
    </div>
  );
}

// ── Step 5: Review ─────────────────────────────────────────────────────────────
function ReviewSection({ title, onEdit, children }: {
  title: string; onEdit: () => void; children: ReactNode;
}) {
  return (
    <div style={{ background: "#f8fafc", borderRadius: 12, padding: "16px 20px", marginBottom: 12 }}>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 12 }}>
        <div style={{ fontSize: 13, fontWeight: 700, color: "#374151" }}>{title}</div>
        <button onClick={onEdit} style={{ fontSize: 12, color: "oklch(0.55 0.18 230)", background: "none", border: "none", cursor: "pointer", fontWeight: 600 }}>Изменить</button>
      </div>
      {children}
    </div>
  );
}

function ReviewRow({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", marginBottom: 6 }}>
      <span style={{ fontSize: 13, color: "#8896a8" }}>{label}</span>
      <span style={{ fontSize: 13, fontWeight: 600, color: "#0d1929" }}>{value}</span>
    </div>
  );
}

function StepReview({ form, segments, categories, reach, onJump }: {
  form: WizardForm;
  segments: SegmentOption[];
  categories: MccOption[];
  reach: Reach;
  onJump: (step: number) => void;
}) {
  const segName = (id: string) => segments.find(s => s.id === id)?.name || id;
  const catName = (code: string) => categories.find(c => c.code === code)?.name || code;

  return (
    <div>
      <ReviewSection title="Основные параметры" onEdit={() => onJump(0)}>
        <ReviewRow label="Название" value={form.name || "—"} />
        <ReviewRow label="Период" value={form.startDate && form.endDate ? `${form.startDate} — ${form.endDate}` : "—"} />
        <ReviewRow label="Ставка кэшбэка" value={<span style={{ color: "oklch(0.45 0.18 160)", fontFamily: "'JetBrains Mono', monospace", fontWeight: 700 }}>{form.cashbackRate}%</span>} />
      </ReviewSection>
      <ReviewSection title="Аудитория" onEdit={() => onJump(1)}>
        <ReviewRow label="Сегменты" value={form.segments.length > 0 ? form.segments.map(segName).join(", ") : "—"} />
        <ReviewRow label="RFM-квантили" value={`${form.rfmMin} — ${form.rfmMax}`} />
        <ReviewRow label="Контрольная группа" value={form.controlShare > 0 ? `${form.controlShare}% без предложений` : "нет — эффект не измеряется"} />
        <ReviewRow label="Охват" value={<span style={{ color: "oklch(0.45 0.18 230)", fontFamily: "'JetBrains Mono', monospace", fontWeight: 700 }}>{reachValue(reach)} клиентов</span>} />
      </ReviewSection>
      <ReviewSection title="Категории MCC" onEdit={() => onJump(2)}>
        <ReviewRow label="Категории" value={form.categories.length > 0 ? form.categories.map(catName).join(", ") : "—"} />
        <ReviewRow label="Мин. транзакция" value={form.categories.length > 0 ? `от ₽${Math.min(...Object.values(form.minTxAmounts)).toLocaleString("ru")}` : "—"} />
      </ReviewSection>
      <ReviewSection title="Бюджет" onEdit={() => onJump(3)}>
        <ReviewRow label="Общий бюджет" value={fmtRub(form.budget)} />
        <ReviewRow label="Дневной лимит" value={fmtRub(form.dailyLimit) + " / день"} />
        <ReviewRow label="Потолок кэшбэка" value={capsSummary(form)} />
        <ReviewRow label="При исчерпании лимита" value="без выплат до конца суток (по Москве)" />
      </ReviewSection>
      <div style={{ background: "linear-gradient(135deg, oklch(0.97 0.04 230), oklch(0.97 0.04 160))", borderRadius: 12, padding: "16px 20px", border: "1px solid oklch(0.85 0.08 230)" }}>
        <div style={{ fontSize: 13, fontWeight: 700, color: "#0d1929", marginBottom: 4, display: "flex", alignItems: "center", gap: 6 }}><Icon name="rocket" size={15} color="#0d1929" /> Готово к запуску</div>
        <div style={{ fontSize: 13, color: "#64748b" }}>Запуск подтверждает другой сотрудник: он проверит условия и запустит кампанию или вернёт её с причиной. До этого клиенты ничего не увидят.</div>
      </div>
    </div>
  );
}

export default Campaigns;
