// «Журнал»: кто из сотрудников что сделал в админке. Только для администратора.
// Слова (что сделано, какое поле) приходят с сервера, здесь — только вид значений.
import { useState, type FormEvent } from "react";
import { Button, Card, Input, LiveStatus, Select, Table, type TableColumn } from "../UI";
import { code, money, muted, when } from "../uiFormat";
import { ROLE_LABELS } from "@/data/mockData";
import type { JournalGroup, StaffAction, StaffChange } from "@/features/journal/api/journalApi";
import { bucketsFromSegmentIds } from "@/shared/api/adapters";
import { panelState, useJournal } from "@/shared/api/live";
import { useReferenceData, type ReferenceData } from "@/shared/model";

const GROUPS: Array<{ value: JournalGroup | "all"; label: string }> = [
  { value: "all",       label: "Все действия" },
  { value: "staff",     label: "Учётки и права" },
  { value: "campaigns", label: "Кампании и лимиты" },
  { value: "money",     label: "Выплаты и операции" },
  { value: "customers", label: "Данные клиентов" },
  { value: "sessions",  label: "Входы" },
];

const RISK: Record<string, string> = { low: "низкий", medium: "средний", high: "высокий" };
const roleName = (role: string) =>
  ROLE_LABELS[role.toLowerCase() as keyof typeof ROLE_LABELS] ?? role;
const percent = (value: unknown) => `${Number(value).toLocaleString("ru", { maximumFractionDigits: 2 })}%`;

// ── Вид значений ──────────────────────────────────────────────────────────────
function one(kind: StaffChange["kind"], value: unknown): string {
  if (value === null || value === undefined) return "нет";
  switch (kind) {
    case "role":    return roleName(String(value));
    case "flag":    return value ? "да" : "нет";
    case "money":   return money(String(value));
    case "percent": return percent(value);
    case "share":   return percent(Number(value) * 100);
    case "moment":  return when(String(value));
    default:        return RISK[String(value)] ?? String(value);
  }
}

/** Названия вместо кодов; у сегмента «Премиум» два дециля — название одно. */
function names(kind: StaffChange["kind"], values: unknown[], ref: ReferenceData): string[] {
  if (kind === "segments") {
    return bucketsFromSegmentIds(values.map(Number))
      .map(id => ref.segments.find(s => s.id === id)?.name ?? id);
  }
  if (kind === "categories") {
    return values.map(v => ref.mccCategories.find(m => m.code === v)?.name ?? `MCC ${String(v)}`);
  }
  return values.map(String);
}

function describe({ kind, was, now }: StaffChange, ref: ReferenceData): string {
  if (kind === "opaque") return "изменено";
  if (Array.isArray(was) && Array.isArray(now)) {
    const [before, after]: unknown[][] = [was, now];
    const added = names(kind, after.filter(v => !before.includes(v)), ref);
    const removed = names(kind, before.filter(v => !after.includes(v)), ref);
    return [
      added.length > 0 && `добавлено — ${added.join(", ")}`,
      removed.length > 0 && `убрано — ${removed.join(", ")}`,
    ].filter(Boolean).join("; ");
  }
  const say = (value: unknown) =>
    (Array.isArray(value) ? names(kind, value, ref).join(", ") : one(kind, value));
  return was === null || was === undefined ? say(now) : `${say(was)} → ${say(now)}`;
}

function Details({ action }: { action: StaffAction }) {
  const ref = useReferenceData();
  if (action.changes.length === 0 && !action.note) return "—";
  return (
    <div style={{ display: "grid", gap: 3, maxWidth: 460, overflowWrap: "anywhere" }}>
      {action.changes.map(change => (
        <div key={change.label}>
          <span style={{ color: "#8896a8" }}>{change.label}:</span> {describe(change, ref)}
        </div>
      ))}
      {action.note && <div>Причина: {action.note}</div>}
    </div>
  );
}

const columns: TableColumn<StaffAction>[] = [
  { key: "at", label: "Когда", render: (_, a) => <span style={{ whiteSpace: "nowrap" }}>{when(a.at)}</span> },
  { key: "email", label: "Кто", render: (_, a) => (
    <div style={{ minWidth: 130 }}>{a.name ?? a.email}{a.name && <div style={code}>{a.email}</div>}</div>
  ) },
  { key: "title", label: "Что сделал", render: (_, a) => <span style={{ fontWeight: 600 }}>{a.title}</span> },
  { key: "target", label: "Над чем", render: (_, a) => (
    <span style={{ overflowWrap: "anywhere" }}>
      {a.target ? (a.action === "role.updated" ? roleName(a.target) : a.target) : "—"}
    </span>
  ) },
  { key: "changes", label: "Подробности", render: (_, a) => <Details action={a} /> },
];

// ── Демо-данные (backend офлайн) ──────────────────────────────────────────────
function demoActions(): Array<StaffAction & { group: JournalGroup }> {
  const ago = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString();
  const row = (
    action_id: number, hours: number, group: JournalGroup, action: string, title: string,
    target: string | null, changes: StaffChange[] = [], note: string | null = null,
  ) => ({
    action_id, at: ago(hours), group, action, title, target, changes, note,
    email: "admin@bank.ru", name: "Аристарх Панин",
  });
  return [
    row(5, 1, "sessions", "session.login", "Вход", null),
    row(4, 20, "money", "payout.confirmed", "Зачисление подтверждено", "№ 2",
        [{ label: "Сумма", kind: "money", now: "451458.00" }, { label: "Не зачислено клиентам", kind: "text", now: 3 }]),
    row(3, 45, "campaigns", "campaign.returned", "Возвращена на доработку", "Осенняя электроника", [], "Бюджет не согласован"),
    row(2, 70, "staff", "role.updated", "Права роли изменены", "ANALYST",
        [{ label: "Выплаты — реестры и зачисление", kind: "flag", was: false, now: true }]),
    row(1, 71, "staff", "user.created", "Учётка создана", "analyst@bank.ru",
        [{ label: "Имя", kind: "text", now: "Иван Петров" }, { label: "Роль", kind: "role", now: "ANALYST" }]),
  ];
}

// ── Страница ──────────────────────────────────────────────────────────────────
function Journal({ isLive }: { isLive: boolean }) {
  const [group, setGroup] = useState<JournalGroup | "all">("all");
  const [input, setInput] = useState("");
  const [search, setSearch] = useState("");
  const [demo] = useState(demoActions);

  const query = useJournal({ group: group === "all" ? null : group, search }, isLive);
  const actions = isLive
    ? query.data?.pages.flatMap(page => page.actions)
    : demo.filter(a => (group === "all" || a.group === group)
        && [a.email, a.name, a.target].join(" ").toLowerCase().includes(search.toLowerCase()));
  const state = isLive ? panelState(query, () => actions?.length === 0)
    : actions?.length ? "ready" : "empty";

  function find(e: FormEvent) {
    e.preventDefault();
    // Тот же запрос ещё раз — обновить список.
    if (isLive && input.trim() === search) void query.refetch();
    setSearch(input.trim());
  }

  return (
    <Card style={{ padding: 24 }}>
      <form onSubmit={find} style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
        <Select label="Действия" value={group} onChange={setGroup} options={GROUPS} />
        <div style={{ flex: "1 1 260px", maxWidth: 420 }}>
          <Input label="Поиск" value={input} onChange={setInput}
                 placeholder="Сотрудник, кампания или номер клиента" />
        </div>
        <Button variant="secondary">Найти</Button>
      </form>
      <div style={{ ...muted, margin: "10px 0 18px" }}>
        Записи нельзя изменить или удалить. Неудачные попытки входа сюда не попадают: они в логах сервера.
      </div>
      {state !== "ready" && (
        <LiveStatus state={state} onRetry={() => query.refetch()} emptyText="Таких действий нет"
                    errorText="Журнал не загрузился: сервер ответил ошибкой." />
      )}
      {state === "ready" && actions && <Table columns={columns} rows={actions} />}
      {isLive && state === "ready" && query.hasNextPage && (
        <div style={{ display: "flex", justifyContent: "center", marginTop: 16 }}>
          <Button variant="secondary" disabled={query.isFetchingNextPage} onClick={() => query.fetchNextPage()}>
            {query.isFetchingNextPage ? "Загрузка…" : "Показать более ранние"}
          </Button>
        </div>
      )}
    </Card>
  );
}

export default Journal;
