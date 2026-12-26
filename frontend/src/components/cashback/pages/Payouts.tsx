// «Выплаты»: деньги клиентам переводит банк, а не система. Сотрудник формирует
// реестр, скачивает файл «кому и сколько» и подтверждает зачисление — только
// тогда клиент видит «Выплачено».
import { useState } from "react";
import { Button, LiveStatus, Modal, Pill, Section, Table, Toast, type TableColumn } from "../UI";
import { calendarDay, money, muted, when } from "../uiFormat";
import {
  notInFile, payoutsApi, type PayoutRegister, type PayoutsOverview,
} from "@/features/payouts/api/payoutsApi";
import { httpStatus } from "@/shared/api/client";
import { panelState, usePayoutMutations, usePayouts } from "@/shared/api/live";
import type { ToastMessage } from "@/shared/model";

const STATUS: Record<PayoutRegister["status"], ["ok" | "warn" | "idle", string]> = {
  OPEN:      ["warn", "Ждёт зачисления"],
  CONFIRMED: ["ok", "Зачислено"],
  CANCELLED: ["idle", "Отменён"],
};
const count = new Intl.NumberFormat("ru");

// ── Демо-данные (backend офлайн) ──────────────────────────────────────────────
function demoOverview(): PayoutsOverview {
  const now = new Date();
  const first = (shift: number) =>
    new Date(Date.UTC(now.getFullYear(), now.getMonth() + shift, 1)).toISOString().slice(0, 10);
  const paid = (id: number, shift: number, amount: string, customers: number, refused = 0): PayoutRegister => ({
    register_id: id, status: "CONFIRMED", payout_date: first(shift), customers, purchases: customers * 2,
    amount, held: "0.00", refused_customers: refused, refused_amount: refused ? "412.00" : "0.00",
    created_by_name: "Аристарх Панин", created_at: `${first(shift)}T07:10:00Z`,
    closed_by_name: "Аристарх Панин", closed_at: `${first(shift)}T13:40:00Z`,
  });
  return {
    due: { customers: 1840, purchases: 3127, amount: "486250.40", held: "310.00" },
    next: { payout_date: first(1), amount: "231904.10" },
    registers: [paid(2, -1, "451870.00", 1712, 3), paid(1, -2, "398112.50", 1590)],
  };
}

// ── Части страницы ────────────────────────────────────────────────────────────
function Totals({ of }: { of: Pick<PayoutRegister, "customers" | "purchases" | "amount" | "held"> }) {
  const cells: Array<[string, string]> = [
    ["К переводу", money(of.amount)],
    ["Клиентов", count.format(of.customers)],
    ["Покупок", count.format(of.purchases)],
  ];
  if (Number(of.held) > 0) cells.push(["Удержано за возвраты", money(of.held)]);
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: "14px 36px" }}>
      {cells.map(([label, value], i) => (
        <div key={label}>
          <div style={{ fontSize: 11, color: "#8896a8", fontWeight: 600, marginBottom: 4 }}>{label}</div>
          <div style={{ fontSize: i === 0 ? 22 : 16, fontWeight: 700, color: "#0d1929" }}>{value}</div>
        </div>
      ))}
    </div>
  );
}

/** Номера через пробел, запятую или с новой строки — как их вставят из ответа банка. */
const numbers = (typed: string) => [...new Set(typed.split(/[\s,;]+/).filter(Boolean))];

function ConfirmModal({ register, busy, unknown, onConfirm, onClose }: {
  register: PayoutRegister; busy: boolean; unknown: { customers: string[]; total: number } | null;
  onConfirm: (refused: string[]) => void; onClose: () => void;
}) {
  const [typed, setTyped] = useState("");
  const refused = numbers(typed);
  const more = unknown ? unknown.total - unknown.customers.length : 0;
  return (
    <Modal open title={`Деньги по реестру № ${register.register_id} зачислены?`} onClose={onClose} width={520}>
      <div style={{ display: "flex", flexDirection: "column", gap: 14, fontSize: 13, color: "#374151" }}>
        <div>
          Подтверждайте, когда банк сообщил о зачислении. Клиенты увидят «Выплачено», и вернуть это назад будет нельзя.
        </div>
        <label style={{ display: "grid", gap: 6, fontWeight: 600, fontSize: 12 }}>
          Кому банк не зачислил (если были отказы)
          <textarea value={typed} onChange={e => setTyped(e.target.value)} rows={4}
                    placeholder="Номера клиентов из файла, каждый с новой строки"
                    style={{ border: "1px solid #e2e8f0", borderRadius: 8, padding: "9px 12px", fontSize: 13,
                             fontFamily: "'JetBrains Mono', monospace", fontWeight: 400, resize: "vertical" }} />
        </label>
        <div style={{ fontSize: 12, color: "#8896a8" }}>Их кэшбэк останется к выплате и войдёт в следующий реестр.</div>
        {unknown && (
          <div role="alert" style={{ color: "#991b1b", overflowWrap: "anywhere" }}>
            Этих номеров в файле нет: {unknown.customers.join(", ")}{more > 0 && ` и ещё ${more}`}. Ничего не изменилось.
          </div>
        )}
        <div style={{ display: "flex", gap: 10 }}>
          <Button style={{ flex: 1 }} disabled={busy} onClick={() => onConfirm(refused)}>
            {refused.length ? `Зачислены всем, кроме ${refused.length}` : "Зачислены всем"}
          </Button>
          <Button variant="secondary" onClick={onClose}>Отмена</Button>
        </div>
      </div>
    </Modal>
  );
}

function CancelModal({ register, busy, onConfirm, onClose }: {
  register: PayoutRegister; busy: boolean; onConfirm: () => void; onClose: () => void;
}) {
  return (
    <Modal open title={`Отменить реестр № ${register.register_id}?`} onClose={onClose} width={480}>
      <div style={{ display: "flex", flexDirection: "column", gap: 16, fontSize: 13, color: "#374151" }}>
        <div>
          Отменяйте, только если банк файл не получил. Иначе он переведёт деньги, а следующий реестр
          заплатит за те же покупки ещё раз.
        </div>
        <div style={{ display: "flex", gap: 10 }}>
          <Button variant="danger" style={{ flex: 1 }} disabled={busy} onClick={onConfirm}>Файл не отправляли, отменить</Button>
          <Button variant="secondary" onClick={onClose}>Не отменять</Button>
        </div>
      </div>
    </Modal>
  );
}

// ── Страница ──────────────────────────────────────────────────────────────────
function Payouts({ isLive }: { isLive: boolean }) {
  const query = usePayouts(isLive);
  const { form, confirm, cancel } = usePayoutMutations();
  const [demo] = useState(demoOverview);
  const [asked, setAsked] = useState<"confirm" | "cancel" | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [toast, setToast] = useState<ToastMessage | null>(null);

  const state = isLive ? panelState(query, () => false) : "ready";
  const data = isLive ? query.data : demo;
  if (!data) {
    return <LiveStatus state={state} onRetry={() => query.refetch()}
                       errorText="Выплаты не загрузились: сервер ответил ошибкой." />;
  }

  const open = data.registers.find(r => r.status === "OPEN");
  const past = data.registers.filter(r => r.status !== "OPEN");
  const busy = form.isPending || confirm.isPending || cancel.isPending;
  const until = (r: { payout_date: string }) => `за покупки до ${calendarDay(r.payout_date)}`;

  /** true — сделано; 409 значит, что на экране было старое состояние. */
  async function run(action: () => Promise<unknown>, done: string, conflict: string): Promise<boolean> {
    if (!isLive) {
      setAsked(null);
      setToast({ msg: "В демо-режиме выплаты не выполняются", type: "info" });
      return false;
    }
    try {
      await action();
      setAsked(null);
      setToast({ msg: done, type: "success" });
      return true;
    } catch (error) {
      if (httpStatus(error) === 409) {
        setAsked(null);
        setToast({ msg: conflict, type: "warning" });
      } // номера не из файла — в окне, остальное — тост от интерцептора
      return false;
    }
  }

  async function download(r: PayoutRegister) {
    if (!isLive) {
      setToast({ msg: "В демо-режиме файла нет", type: "info" });
      return;
    }
    setDownloading(true);
    try {
      const url = URL.createObjectURL(await payoutsApi.file(r.register_id));
      const link = Object.assign(document.createElement("a"), { href: url, download: `payout-${r.register_id}.csv` });
      link.click();
      URL.revokeObjectURL(url);
    } catch {
      // Тост показал интерцептор; реестр могли отменить.
      void query.refetch();
    } finally {
      setDownloading(false);
    }
  }

  const columns: TableColumn<PayoutRegister>[] = [
    { key: "register_id", label: "Реестр", render: (_, r) => (
      <><div style={{ whiteSpace: "nowrap" }}>№ {r.register_id}</div><div style={muted}>{until(r)}</div></>
    ) },
    { key: "amount", label: "Сумма", align: "right", render: (_, r) => (
      <><strong style={{ whiteSpace: "nowrap" }}>{money(r.amount)}</strong>
        <div style={muted}>клиентов: {count.format(r.customers)}</div></>
    ) },
    { key: "status", label: "Итог", render: (_, r) => (
      <>
        <Pill tone={STATUS[r.status][0]}>{STATUS[r.status][1]}</Pill>
        {r.refused_customers > 0 && (
          <div style={muted}>Не зачислено клиентам: {count.format(r.refused_customers)}, {money(r.refused_amount)}</div>
        )}
      </>
    ) },
    { key: "closed_at", label: "Кто и когда", render: (_, r) => (
      <><div>{r.closed_by_name ?? "—"}</div>{r.closed_at && <div style={muted}>{when(r.closed_at)}</div>}</>
    ) },
    { key: "purchases", label: "", align: "right", render: (_, r) => r.status === "CONFIRMED" && (
      <Button size="sm" variant="secondary" disabled={downloading} onClick={() => download(r)}>Файл</Button>
    ) },
  ];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20, maxWidth: 1100 }}>
      {state === "error" && (
        <LiveStatus state="error" onRetry={() => query.refetch()}
                    errorText="Не удалось обновить: ниже — прежние данные." />
      )}

      {open ? (
        <Section testid="payout-open" title={`Реестр № ${open.register_id} ждёт зачисления`}
                 about={`Сформирован ${when(open.created_at)}${open.created_by_name ? `, ${open.created_by_name}` : ""}, ${until(open)}.`}>
          <Totals of={open} />
          <ol style={{ margin: "18px 0", paddingLeft: 18, listStyle: "decimal", fontSize: 13, color: "#374151", display: "grid", gap: 6 }}>
            {open.customers > 0
              ? <li>Скачайте файл и передайте его банку: в нём номер клиента и сумма.</li>
              : <li>Переводить некому: весь кэшбэк ушёл в счёт возвратов. Файл банку не нужен.</li>}
            <li>{open.customers > 0 ? "Когда банк зачислит деньги, подтвердите это здесь." : "Подтвердите реестр, чтобы возвраты закрылись."}</li>
          </ol>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
            {open.customers > 0 && (
              <Button variant="secondary" disabled={downloading} onClick={() => download(open)}>Скачать файл</Button>
            )}
            <Button disabled={busy} onClick={() => { confirm.reset(); setAsked("confirm"); }}>Деньги зачислены</Button>
            <Button variant="ghost" disabled={busy} onClick={() => setAsked("cancel")}>Отменить реестр</Button>
          </div>
        </Section>
      ) : data.due && (
        <Section testid="payout-due" title="К выплате"
                 about="Весь кэшбэк за покупки прошлых месяцев, который клиенты ещё не получили.">
          {data.due.purchases === 0
            ? <LiveStatus state="empty" emptyText="Выплачивать пока нечего" />
            : (
              <>
                <Totals of={data.due} />
                <div style={{ marginTop: 18 }}>
                  <Button disabled={busy} onClick={() => run(
                    () => form.mutateAsync(), "Реестр сформирован: скачайте файл для банка",
                    "Реестр уже сформировал другой сотрудник",
                  )}>Сформировать реестр</Button>
                </div>
              </>
            )}
        </Section>
      )}

      <div data-testid="payout-next" style={{ fontSize: 13, color: "#64748b" }}>
        {calendarDay(data.next.payout_date)} к выплате добавится кэшбэк за этот месяц, сейчас это {money(data.next.amount)}.
      </div>

      <Section testid="payout-registers" title="Прошлые реестры"
               about="Кому и сколько перевели. По номеру реестра в карточке клиента видно, с какой выплатой ушёл его кэшбэк.">
        {past.length === 0
          ? <LiveStatus state="empty" emptyText="Выплат ещё не было" />
          : <Table columns={columns} rows={past} />}
      </Section>

      {open && asked === "confirm" && (
        <ConfirmModal register={open} busy={busy} unknown={notInFile(confirm.error)}
                      onConfirm={refused => run(
                        () => confirm.mutateAsync({ id: open.register_id, refused }),
                        "Зачисление подтверждено", "Реестр уже закрыл другой сотрудник",
                      )}
                      onClose={() => setAsked(null)} />
      )}
      {open && asked === "cancel" && (
        <CancelModal register={open} busy={busy} onClose={() => setAsked(null)}
                     onConfirm={() => run(
                       () => cancel.mutateAsync(open.register_id),
                       "Реестр отменён", "Реестр уже закрыл другой сотрудник",
                     )} />
      )}
      {toast && <Toast message={toast.msg} type={toast.type} onClose={() => setToast(null)} />}
    </div>
  );
}

export default Payouts;
