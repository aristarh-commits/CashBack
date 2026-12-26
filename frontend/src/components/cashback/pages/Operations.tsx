// «Операции»: то, что без человека не разрешится, — покупки без кэшбэка,
// отложенные покупки начислений и ETL, — состояние ночных задач и долги
// клиентов после возвратов (их удерживает выплата, здесь только видно). Для
// администратора: действия здесь начисляют деньги. Каждое попадает в журнал.
import { useState, type ReactNode } from "react";
import { Button, Card, Input, LiveStatus, Modal, Table, Toast, type TableColumn } from "../UI";
import type {
  DeadLetter, NightlyJob, OperationRequest, OperationRequestCreate, OperationsOverview,
  QuarantineFile, RefundDebt, UnpaidFinding,
} from "@/features/operations/api/operationsApi";
import { httpStatus } from "@/shared/api/client";
import { panelState, useOperationRequest, useOperations } from "@/shared/api/live";
import { useReferenceData, type ToastMessage } from "@/shared/model";

type OperationObject = OperationRequestCreate["object"];
type OperationAction = OperationRequestCreate["action"];

const RETRY: Record<OperationObject, { button: string; pending: string; done: string }> = {
  unpaid:      { button: "Начислить",        pending: "начисляется…",        done: "Начисляем кэшбэк, итог появится в журнале" },
  dead_letter: { button: "Обработать снова", pending: "обрабатывается…",     done: "Обрабатываем снова, итог появится в журнале" },
  quarantine:  { button: "Загрузить снова",  pending: "ждёт загрузки…",      done: "Загрузим в течение 5 минут, итог появится в журнале" },
};
const JOURNAL_ACTION: Record<Exclude<OperationAction, "retry">, string> = {
  close: "закрыть", reopen: "отменить закрытие",
};
/** Куда смотреть, если действие никто не исполняет. */
const EXECUTOR: Record<OperationObject, string> = {
  unpaid:      "Проверьте сервис начислений (transaction_listener)",
  dead_letter: "Проверьте сервис начислений (transaction_listener)",
  quarantine:  "Проверьте в Airflow запуски cashback_operations",
};
const OBJECT_LABEL: Record<OperationObject, string> = {
  unpaid: "Покупка без кэшбэка", dead_letter: "Отложенная покупка", quarantine: "Файл загрузки",
};
const JOB_LABELS: Record<string, string> = {
  load:        "Загрузка покупок",
  features:    "Признаки клиентов",
  reconcile:   "Поиск покупок без кэшбэка",
  quarantine:  "Подсчёт отложенных записей",
  popularity:  "Популярность категорий",
  effect:      "Эффект кампаний",
  cleanup:     "Удаление старых файлов",
  history:     "Удаление истории Airflow",
  ml_training: "Обучение модели (раз в неделю)",
};
const JOB_ORDER = Object.keys(JOB_LABELS);
const FILE_KIND: Record<string, string> = {
  dead_letter: "Не удалось прочитать",
  rejected:    "Не прошли проверку",
  ch_rejected: "Не приняла ClickHouse",
};
const CAMPAIGN_STATUS: Record<string, string> = {
  DRAFT: "черновик", ACTIVE: "активна", PAUSED: "на паузе", COMPLETED: "завершена",
};

const money = (value: string | number) =>
  `${Number(value).toLocaleString("ru", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
const when = (iso: string) => new Date(iso).toLocaleString("ru", {
  day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
});
/** Номер сообщения без служебного времени: «0:42@1766224800123» → «0:42». */
const shortTarget = (r: OperationRequest) =>
  r.object === "dead_letter" ? `сообщение ${r.target.split("@")[0]}` : r.target;

// ── Демо-данные (backend офлайн) ──────────────────────────────────────────────
const ago = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString();

function demoOverview(): OperationsOverview {
  return {
    jobs: JOB_ORDER.map(job => ({
      job, succeeded_at: ago(job === "ml_training" ? 60 : 9), overdue: false,
      rejected: false, outcome: job === "ml_training" ? "promoted" : null,
    })),
    unpaid: {
      total: 2, cashback: "418.50",
      items: [
        { transaction_id: "demo-tx-1042", user_id: "u-10293", campaign_id: "c1", campaign_name: "Кэшбэк на супермаркеты",
          campaign_status: "ACTIVE", mcc_code: "5411", amount: "5370.00", cashback: "268.50",
          transaction_at: ago(52), found_at: ago(9), pending: null },
        { transaction_id: "demo-tx-1077", user_id: "u-10877", campaign_id: "c2", campaign_name: "Рестораны выходного дня",
          campaign_status: "PAUSED", mcc_code: "5812", amount: "3000.00", cashback: "150.00",
          transaction_at: ago(40), found_at: ago(9), pending: null },
      ],
    },
    dead_letters: {
      total: 1,
      items: [
        { letter_id: "0:42@0", message_at: ago(30), source: "transactions.raw[1]@90210",
          error: "ValueError: unknown currency 'RUR'",
          event: { transaction_id: "demo-tx-1101", amount: "990.00", mcc_code: "5912" }, pending: null },
      ],
    },
    quarantine: {
      total: 1, entries: 12,
      items: [
        { file: "dt=2026-12-20/rejected_demo.jsonl", kind: "rejected", entries: 12,
          reasons: [{ text: "неизвестная категория 0000", count: 12 }], pending: null },
      ],
    },
    refund_debts: {
      total: 1, owed: "310.00", covered: "120.00",
      items: [
        { user_id: "u-10412", external_id: "client-10412", owed: "310.00", covered: "120.00", last_refund_at: ago(70) },
      ],
    },
    requests: [
      { request_id: "demo-r1", object: "unpaid", action: "retry", target: "demo-tx-0987", reason: null,
        requested_by_email: "admin@bank.ru", requested_at: ago(20), status: "DONE",
        result: "кэшбэк начислен", finished_at: ago(20), can_reopen: false, stuck: false },
      { request_id: "demo-r2", object: "unpaid", action: "close", target: "demo-tx-0951", reason: "кампания стояла на паузе",
        requested_by_email: "admin@bank.ru", requested_at: ago(44), status: "DONE",
        result: "закрыто", finished_at: ago(44), can_reopen: true, stuck: false },
    ],
  };
}

// ── Части страницы ────────────────────────────────────────────────────────────
function Pill({ children, tone }: { children: ReactNode; tone: "ok" | "warn" | "bad" | "idle" }) {
  const c = {
    ok:   { bg: "oklch(0.93 0.06 160)", color: "oklch(0.35 0.15 160)" },
    warn: { bg: "#fef3c7", color: "#92400e" },
    bad:  { bg: "#fee2e2", color: "#991b1b" },
    idle: { bg: "#f1f5f9", color: "#64748b" },
  }[tone];
  return (
    <span style={{
      display: "inline-flex", padding: "3px 10px", borderRadius: 20, fontSize: 11, fontWeight: 700,
      background: c.bg, color: c.color, whiteSpace: "nowrap",
    }}>{children}</span>
  );
}

function Job({ job }: { job: NightlyJob }) {
  const [tone, label] = job.overdue ? ["bad", "Просрочено"] as const
    : job.rejected ? ["warn", "Модель забракована"] as const
    : ["ok", "В норме"] as const;
  return (
    <div data-testid={`job-${job.job}`} style={{ border: "1px solid #e8edf4", borderRadius: 10, padding: "12px 14px" }}>
      <div style={{ fontSize: 13, fontWeight: 600, color: "#0d1929", marginBottom: 8 }}>
        {JOB_LABELS[job.job] ?? job.job}
      </div>
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
        <Pill tone={tone}>{label}</Pill>
        <span style={{ fontSize: 11, color: "#8896a8" }}>{when(job.succeeded_at)}</span>
      </div>
      {job.rejected && job.outcome && (
        <div style={{ fontSize: 11, color: "#92400e", marginTop: 8 }}>
          Причина: {job.outcome}. Работает прежняя модель.
        </div>
      )}
    </div>
  );
}

function Section({ title, about, count, children, action, testid }: {
  title: string; about: string; count?: number; children: ReactNode; action?: ReactNode; testid: string;
}) {
  return (
    <div data-testid={testid}>
    <Card style={{ padding: 24 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, marginBottom: 14, flexWrap: "wrap" }}>
        <div>
          <div style={{ fontSize: 14, fontWeight: 700, color: "#0d1929" }}>
            {title}{count !== undefined && <span style={{ color: "#8896a8", fontWeight: 600 }}> · {count}</span>}
          </div>
          <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4, maxWidth: 760 }}>{about}</div>
        </div>
        {action}
      </div>
      {children}
    </Card>
    </div>
  );
}

const muted = { fontSize: 11, color: "#8896a8", marginTop: 3 };
const code = { ...muted, fontFamily: "'JetBrains Mono', monospace", overflowWrap: "anywhere" as const };

interface Pending { object: OperationObject; action: OperationAction; targets: string[]; note: string }

// ── Страница ──────────────────────────────────────────────────────────────────
function Operations({ isLive }: { isLive: boolean }) {
  const { mccCategories } = useReferenceData();
  const query = useOperations(isLive);
  const request = useOperationRequest();
  const [demo] = useState(demoOverview);
  const [confirm, setConfirm] = useState<Pending | null>(null);
  const [toast, setToast] = useState<ToastMessage | null>(null);

  const state = isLive ? panelState(query, () => false) : "ready";
  const data = isLive ? query.data : demo;
  if (!data) {
    return <LiveStatus state={state} onRetry={() => query.refetch()}
                       errorText="Операции не загрузились: сервер ответил ошибкой." />;
  }

  const mccName = (mcc: string) => mccCategories.find(m => m.code === mcc)?.name ?? `MCC ${mcc}`;
  /** Чем кончилась последняя попытка: цель всё ещё в списке — значит, не вышло. */
  const lastFailure = (object: OperationObject, target: string) => {
    const last = data.requests.find(r => r.object === object && r.target === target);
    return last?.status === "FAILED" ? last.result : null;
  };

  async function run(p: Pending, reason: string | null) {
    if (!isLive) {
      setConfirm(null);
      setToast({ msg: "В демо-режиме операции не выполняются", type: "info" });
      return;
    }
    try {
      const { skipped } = await request.mutateAsync({
        object: p.object, action: p.action, targets: p.targets, reason,
      });
      setConfirm(null);
      const later = p.object === "quarantine";
      const done = p.action === "retry" ? RETRY[p.object].done
        : p.action === "close" ? (later ? "Закроем в течение 5 минут" : "Закрыто")
        : later ? "Вернём в течение 5 минут, итог появится в журнале" : "Возвращено в список";
      setToast(skipped.length
        ? { msg: `${done}. Пропущено, уже разобрано или в работе: ${skipped.length}`, type: "warning" }
        : { msg: done, type: "success" });
    } catch (error) {
      if (httpStatus(error) === 409) {
        setConfirm(null);
        setToast({
          msg: p.action === "reopen" ? "Отменить закрытие уже нельзя" : "Уже разобрано или в работе",
          type: "warning",
        });
      } // остальное — тост от интерцептора
    }
  }

  function rowActions(object: OperationObject, target: string, pending: OperationAction | null | undefined, note: string) {
    if (pending) return <Pill tone="idle">{pending === "retry" ? RETRY[object].pending : "закрывается…"}</Pill>;
    const one = { object, targets: [target], note };
    return (
      <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
        <Button size="sm" disabled={request.isPending}
                onClick={() => run({ ...one, action: "retry" }, null)}>{RETRY[object].button}</Button>
        <Button size="sm" variant="secondary" disabled={request.isPending}
                onClick={() => setConfirm({ ...one, action: "close" })}>Закрыть</Button>
      </div>
    );
  }

  function retryAll(object: OperationObject, targets: string[], note: string) {
    if (targets.length < 2) return null;
    return (
      <Button size="sm" variant="secondary" disabled={request.isPending}
              onClick={() => setConfirm({ object, action: "retry", targets, note })}>
        {RETRY[object].button} все ({targets.length})
      </Button>
    );
  }

  const failed = (object: OperationObject, target: string) => {
    const result = lastFailure(object, target);
    return result && <div style={{ ...muted, color: "#991b1b" }}>Не вышло: {result}</div>;
  };
  const shownOf = (shown: number, total: number) => total > shown && (
    <div style={{ ...muted, marginTop: 12 }}>Показаны {shown} самых старых из {total}</div>
  );

  const unpaidColumns: TableColumn<UnpaidFinding>[] = [
    { key: "transaction_at", label: "Покупка", render: (_, f) => (
      <>
        <div>{mccName(f.mcc_code)}, {money(f.amount)}</div>
        <div style={muted}>{when(f.transaction_at)}</div>
        <div style={code}>{f.transaction_id}</div>
        {failed("unpaid", f.transaction_id)}
      </>
    ) },
    { key: "campaign_name", label: "Кампания", render: (_, f) => (
      <>
        <div>{f.campaign_name}</div>
        <div style={muted}>{CAMPAIGN_STATUS[f.campaign_status] ?? f.campaign_status}</div>
      </>
    ) },
    { key: "cashback", label: "Кэшбэк", align: "right", render: (_, f) => <strong style={{ whiteSpace: "nowrap" }}>{money(f.cashback)}</strong> },
    { key: "pending", label: "", align: "right", render: (_, f) =>
      rowActions("unpaid", f.transaction_id, f.pending, `Покупка на ${money(f.amount)}, кэшбэк ${money(f.cashback)}`) },
  ];
  const letterColumns: TableColumn<DeadLetter>[] = [
    { key: "event", label: "Содержимое", render: (_, l) => (
      <>
        {l.event
          ? Object.entries(l.event).map(([name, value]) => (
              <div key={name} style={{ ...code, marginTop: 0 }}>{name}: {value ?? "—"}</div>
            ))
          : <div>Не удалось прочитать</div>}
        <div style={muted}>{when(l.message_at)}</div>
        {failed("dead_letter", l.letter_id)}
      </>
    ) },
    { key: "error", label: "Ошибка", render: (_, l) => (
      <><div style={{ overflowWrap: "anywhere" }}>{l.error}</div><div style={code}>{l.source}</div></>
    ) },
    { key: "pending", label: "", align: "right", render: (_, l) =>
      rowActions("dead_letter", l.letter_id, l.pending, `Сообщение от ${when(l.message_at)}`) },
  ];
  const fileColumns: TableColumn<QuarantineFile>[] = [
    { key: "file", label: "Файл", render: (_, f) => (
      <><div>{FILE_KIND[f.kind] ?? f.kind}</div><div style={code}>{f.file}</div>{failed("quarantine", f.file)}</>
    ) },
    { key: "reasons", label: "Причины", render: (_, f) => f.reasons.map(r => (
      <div key={r.text} style={{ overflowWrap: "anywhere" }}>{r.text} <span style={{ color: "#8896a8" }}>× {r.count}</span></div>
    )) },
    { key: "entries", label: "Записей", align: "right" },
    { key: "pending", label: "", align: "right", render: (_, f) =>
      rowActions("quarantine", f.file, f.pending, `Записей в файле: ${f.entries}`) },
  ];
  const debtColumns: TableColumn<RefundDebt>[] = [
    { key: "external_id", label: "Клиент", render: (_, d) => (
      <><div style={{ overflowWrap: "anywhere" }}>{d.external_id}</div><div style={code}>{d.user_id}</div></>
    ) },
    { key: "last_refund_at", label: "Последний возврат", render: (_, d) => (
      <span style={{ whiteSpace: "nowrap" }}>{d.last_refund_at ? when(d.last_refund_at) : "—"}</span>
    ) },
    { key: "owed", label: "Долг", align: "right", render: (_, d) => <strong style={{ whiteSpace: "nowrap" }}>{money(d.owed)}</strong> },
    { key: "covered", label: "Удержим из начисленного", align: "right", render: (_, d) => <span style={{ whiteSpace: "nowrap" }}>{money(d.covered)}</span> },
    { key: "user_id", label: "Пока не с чего удержать", align: "right", render: (_, d) => {
      const left = Number(d.owed) - Number(d.covered);
      return <span style={{ whiteSpace: "nowrap", color: left > 0 ? "#92400e" : "#8896a8" }}>{money(left)}</span>;
    } },
  ];
  const requestColumns: TableColumn<OperationRequest>[] = [
    { key: "requested_at", label: "Когда", render: (_, r) => <span style={{ whiteSpace: "nowrap" }}>{when(r.requested_at)}</span> },
    { key: "requested_by_email", label: "Кто" },
    { key: "target", label: "Что", render: (_, r) => (
      <><div>{OBJECT_LABEL[r.object]}: {r.action === "retry" ? RETRY[r.object].button.toLowerCase() : JOURNAL_ACTION[r.action]}</div>
        <div style={code}>{shortTarget(r)}</div></>
    ) },
    { key: "result", label: "Итог", render: (_, r) => (
      <><Pill tone={r.status === "DONE" ? "ok" : r.status === "FAILED" ? "bad" : r.stuck ? "warn" : "idle"}>
          {r.status === "DONE" ? "Готово" : r.status === "FAILED" ? "Не вышло" : r.stuck ? "Ждёт слишком долго" : "Ждёт"}
        </Pill>
        {r.stuck && <div style={muted}>{EXECUTOR[r.object]}</div>}
        {r.result && <div style={muted}>{r.result}</div>}
        {r.reason && <div style={muted}>Причина: {r.reason}</div>}</>
    ) },
    { key: "can_reopen", label: "", align: "right", render: (_, r) => r.can_reopen && (
      <Button size="sm" variant="secondary" disabled={request.isPending}
              onClick={() => run({ object: r.object, action: "reopen", targets: [r.target], note: "" }, null)}>
        Отменить закрытие
      </Button>
    ) },
  ];

  const free = <T extends { pending?: OperationAction | null }>(items: T[]) => items.filter(i => !i.pending);
  const freeUnpaid = free(data.unpaid.items);
  const freeLetters = free(data.dead_letters.items);
  const freeFiles = free(data.quarantine.items);
  const debts = data.refund_debts;
  const jobs = [...data.jobs].sort((a, b) => JOB_ORDER.indexOf(a.job) - JOB_ORDER.indexOf(b.job));

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20, maxWidth: 1400 }}>
      {state === "error" && (
        <LiveStatus state="error" onRetry={() => query.refetch()}
                    errorText="Не удалось обновить: ниже — прежние данные." />
      )}

      <Section testid="ops-jobs" title="Ночные задачи"
               about="Когда каждая задача в последний раз прошла успешно. «Просрочено» — тот же порог, что у алертов.">
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: 12 }}>
          {jobs.map(job => <Job key={job.job} job={job} />)}
        </div>
      </Section>

      <Section testid="ops-unpaid" title="Покупки без кэшбэка" count={data.unpaid.total}
               about={"Их нашла ночная сверка. «Начислить» заново проверяет правила кампании; дважды кэшбэк не начислится."
                 + (data.unpaid.total ? ` Всего к начислению: ${money(data.unpaid.cashback)}.` : "")}
               action={retryAll("unpaid", freeUnpaid.map(f => f.transaction_id),
                 `Покупок: ${freeUnpaid.length}, кэшбэк на ${money(freeUnpaid.reduce((sum, f) => sum + Number(f.cashback), 0))}`)}>
        {data.unpaid.items.length === 0
          ? <LiveStatus state="empty" emptyText="Таких покупок нет" />
          : <Table columns={unpaidColumns} rows={data.unpaid.items} />}
        {shownOf(data.unpaid.items.length, data.unpaid.total)}
      </Section>

      <Section testid="ops-letters" title="Отложенные покупки: начисления" count={data.dead_letters.total}
               about="Покупки и возвраты, которые сервис начислений не смог обработать. Повторите, когда причина исправлена."
               action={retryAll("dead_letter", freeLetters.map(l => l.letter_id), `Сообщений: ${freeLetters.length}`)}>
        {data.dead_letters.items.length === 0
          ? <LiveStatus state="empty" emptyText="Отложенных покупок нет" />
          : <Table columns={letterColumns} rows={data.dead_letters.items} />}
        {shownOf(data.dead_letters.items.length, data.dead_letters.total)}
      </Section>

      <Section testid="ops-files" title="Отложенные покупки: ночная загрузка" count={data.quarantine.entries}
               about="Записи, которые не попали в аналитику. Список обновляет ночной запуск, действия выполняются в течение 5 минут. То же сообщение часто отложено и в начислениях: разберите оба."
               action={retryAll("quarantine", freeFiles.map(f => f.file),
                 `Файлов: ${freeFiles.length}, записей: ${freeFiles.reduce((sum, f) => sum + f.entries, 0)}`)}>
        {data.quarantine.items.length === 0
          ? <LiveStatus state="empty" emptyText="Отложенных записей нет" />
          : <Table columns={fileColumns} rows={data.quarantine.items} />}
        {shownOf(data.quarantine.items.length, data.quarantine.total)}
      </Section>

      <Section testid="ops-debts" title="Долги после возвратов" count={debts.total}
               about={"Клиенту выплатили кэшбэк, а потом он вернул покупку. Долг сам удерживается из его следующих выплат, делать ничего не нужно."
                 + (debts.total ? ` Всего должны: ${money(debts.owed)}, пока не с чего удержать: ${money(Number(debts.owed) - Number(debts.covered))}.` : "")}>
        {debts.items.length === 0
          ? <LiveStatus state="empty" emptyText="Долгов нет" />
          : <Table columns={debtColumns} rows={debts.items} />}
        {debts.total > debts.items.length && (
          <div style={{ ...muted, marginTop: 12 }}>Показаны {debts.items.length} из {debts.total}: у кого больше всего не с чего удержать</div>
        )}
      </Section>

      <Section testid="ops-journal" title="Журнал действий"
               about="Последние 50 действий с этой страницы: кто, что и чем кончилось. Закрыли по ошибке — отмените закрытие здесь.">
        {data.requests.length === 0
          ? <LiveStatus state="empty" emptyText="Действий ещё не было" />
          : <Table columns={requestColumns} rows={data.requests} />}
      </Section>

      {confirm && (
        <ConfirmModal key={`${confirm.object}:${confirm.targets.join()}`} pending={confirm} busy={request.isPending}
                      onConfirm={reason => run(confirm, reason)} onClose={() => setConfirm(null)} />
      )}
      {toast && <Toast message={toast.msg} type={toast.type} onClose={() => setToast(null)} />}
    </div>
  );
}

/** Закрыть — только с причиной; повторить сразу всё — с подтверждением. */
function ConfirmModal({ pending, busy, onConfirm, onClose }: {
  pending: Pending; busy: boolean; onConfirm: (reason: string | null) => void; onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const closing = pending.action === "close";
  const button = closing ? "Закрыть без обработки" : RETRY[pending.object].button;
  return (
    <Modal open title={closing ? OBJECT_LABEL[pending.object] : `${button} все?`} onClose={onClose} width={480}>
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div style={{ fontSize: 13, color: "#374151" }}>{pending.note}</div>
        {closing && (
          <>
            <Input label="Причина" value={reason} onChange={setReason} required
                   placeholder="Например: кампания стояла на паузе" />
            <div style={{ fontSize: 12, color: "#8896a8" }}>
              {pending.object === "unpaid"
                ? "Кэшбэк по этой покупке начислен не будет."
                : "Содержимое обработано не будет."} Закрытие можно отменить в журнале.
            </div>
          </>
        )}
        <div style={{ display: "flex", gap: 10 }}>
          <Button variant={closing ? "danger" : "primary"} style={{ flex: 1 }}
                  disabled={busy || (closing && !reason.trim())}
                  onClick={() => onConfirm(closing ? reason.trim() : null)}>{button}</Button>
          <Button variant="secondary" onClick={onClose}>Отмена</Button>
        </div>
      </div>
    </Modal>
  );
}

export default Operations;
