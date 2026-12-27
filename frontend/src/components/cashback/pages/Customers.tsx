// «Клиенты»: карточка по номеру — чтобы поддержка могла ответить, почему не
// пришёл кэшбэк. Здесь личные данные: страница закрыта правом «Клиенты»,
// каждый просмотр записывается в журнал сервиса. Менять отсюда можно одно:
// администратор обезличивает клиента по его заявлению.
import { useState, type FormEvent, type ReactNode } from "react";
import { Button, Card, Input, LiveStatus, Modal, Pill, Section, Table, type TableColumn } from "../UI";
import { code, money, muted, when } from "../uiFormat";
import type {
  CustomerAccrual, CustomerCampaign, CustomerCard, CustomerErasure, CustomerOffer, CustomerRefusal,
} from "@/features/customers/api/customersApi";
import { httpStatus } from "@/shared/api/client";
import { panelState, useCustomerCard, useErasureMutations, useErasures } from "@/shared/api/live";
import { useReferenceData } from "@/shared/model";

type Tone = "ok" | "warn" | "bad" | "idle";

const CONSENT: Record<"GRANTED" | "REVOKED" | "PENDING" | "NONE", [Tone, string]> = {
  GRANTED: ["ok", "Согласие дано"],
  REVOKED: ["bad", "Согласие отозвано"],
  PENDING: ["warn", "Согласие не подтверждено"],
  NONE:    ["bad", "Согласия не было"],
};
const OFFER_STATUS: Record<CustomerOffer["status"], [Tone, string]> = {
  PENDING:  ["idle", "Ждёт ответа"],
  ACCEPTED: ["ok", "Принято"],
  DECLINED: ["idle", "Отклонено"],
  SNOOZE:   ["idle", "Отложено"],
  EXPIRED:  ["idle", "Истекло"],
};

const ERASURE_STATUS: Record<CustomerErasure["status"], [Tone, string]> = {
  WAITING:   ["warn", "Ждёт"],
  DONE:      ["ok", "Обезличен"],
  CANCELLED: ["idle", "Отменён"],
};
const WAITS_FOR: Record<CustomerErasure["waits_for"][number], string> = {
  payout:     "выплаты уже начисленного кэшбэка",
  operations: "решения по его покупкам на странице «Операции»",
};
const waitsFor = (e: CustomerErasure) =>
  e.waits_for.length ? e.waits_for.map(w => WAITS_FOR[w]).join(" и ") : "ближайшей ночной загрузки";

/** «2027-01-01» → «01.01.2027»: дата без времени, часовой пояс ни при чём. */
const day = (iso: string) => iso.split("-").reverse().join(".");

// ── Демо-данные (backend офлайн) ──────────────────────────────────────────────
const DEMO_NUMBER = "client-10412";
const ago = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString();

function demoCard(): CustomerCard {
  const now = new Date();
  const nextPayout = new Date(Date.UTC(now.getFullYear(), now.getMonth() + 1, 1)).toISOString().slice(0, 10);
  const lastPayout = new Date(Date.UTC(now.getFullYear(), now.getMonth(), 1)).toISOString().slice(0, 10);
  return {
    user_id: "7f0c1f1e-6a55-4d0e-9b0a-0c5a5be10412", external_id: DEMO_NUMBER,
    segment: "Премиум", rfm_score: 4, registered_at: ago(24 * 400),
    consent: "GRANTED", consent_at: ago(24 * 390), anonymised_at: null, erasure: null, excluded_mcc: ["5812"],
    money: { pending: "268.50", paid: "1240.00", refund_debt: "310.00" },
    rows_shown: 50,
    accruals: [
      { transaction_id: "demo-tx-2051", campaign_name: "Кэшбэк на супермаркеты", mcc_code: "5411", amount: "5370.00",
        cashback: "268.50", status: "PENDING", purchased_at: ago(50), payout_date: nextPayout, paid_amount: null, payout_register: null, payout_refused: false,
        refunded_amount: "0", refunded_cashback: "0", last_refund_at: null },
      { transaction_id: "demo-tx-1998", campaign_name: "Кэшбэк на супермаркеты", mcc_code: "5411", amount: "6200.00",
        cashback: "0.00", status: "CANCELLED", purchased_at: ago(24 * 40), payout_date: null, paid_amount: "310.00", payout_register: 1, payout_refused: false,
        refunded_amount: "6200.00", refunded_cashback: "310.00", last_refund_at: ago(70) },
      { transaction_id: "demo-tx-1903", campaign_name: "Аптеки", mcc_code: "5912", amount: "18600.00",
        cashback: "930.00", status: "PAID", purchased_at: ago(24 * 45), payout_date: lastPayout, paid_amount: null, payout_register: 2, payout_refused: false,
        refunded_amount: "0", refunded_cashback: "0", last_refund_at: null },
    ],
    refusals: [
      { transaction_id: "demo-tx-2063", campaign_name: "Аптеки", mcc_code: "5912", amount: "740.00", purchased_at: ago(20),
        code: "accepted_after_purchase", reason: "Предложение принято после покупки", causes: [] },
      { transaction_id: "demo-tx-2040", campaign_name: "Летний кэшбэк", mcc_code: "5541", amount: "2100.00",
        purchased_at: ago(24 * 5), code: "not_eligible", reason: "Условия кампании не выполнены",
        causes: ["бюджет кампании выбран"] },
    ],
    waiting: [{ kind: "unpaid", transaction_id: "demo-tx-1042", since: ago(9) }],
    offers: [
      { recommendation_id: "o1", campaign_name: "Аптеки", mcc_code: "5912", cashback_rate: "5.00", status: "ACCEPTED",
        offered_at: ago(60), responded_at: ago(18), expires_at: ago(-110), used_by: null },
      { recommendation_id: "o2", campaign_name: "Кэшбэк на супермаркеты", mcc_code: "5411", cashback_rate: "5.00",
        status: "ACCEPTED", offered_at: ago(80), responded_at: ago(72), expires_at: ago(-88), used_by: "demo-tx-2051" },
    ],
    campaigns: [
      { campaign_id: "c1", name: "Аптеки", causes: [] },
      { campaign_id: "c2", name: "Путешествия", causes: ["сегмент клиента не входит в кампанию"] },
    ],
  };
}

// ── Части страницы ────────────────────────────────────────────────────────────
function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div>
      <div style={{ fontSize: 11, color: "#8896a8", fontWeight: 600, marginBottom: 6 }}>{label}</div>
      <div style={{ fontSize: 13, color: "#0d1929", overflowWrap: "anywhere" }}>{children}</div>
    </div>
  );
}

function ErasureNotice({ erasure: e, onCancel, busy }: {
  erasure: CustomerErasure; onCancel?: () => void; busy: boolean;
}) {
  return (
    <div data-testid="customer-erasure" style={{
      background: "#fffbeb", border: "1px solid #fcd34d", borderRadius: 10, padding: "12px 14px",
      fontSize: 13, color: "#92400e", marginBottom: 18,
      display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap",
    }}>
      <div style={{ flex: "1 1 320px" }}>
        <div>Клиента обезличат после {waitsFor(e)}.</div>
        <div style={{ fontSize: 12, marginTop: 4, overflowWrap: "anywhere" }}>
          {when(e.requested_at)}, {e.requested_by_email}: {e.reason}
        </div>
      </div>
      {onCancel && <Button variant="secondary" size="sm" disabled={busy} onClick={onCancel}>Отменить запрос</Button>}
    </div>
  );
}

function ErasureModal({ card, busy, onConfirm, onClose }: {
  card: CustomerCard; busy: boolean; onConfirm: (number: string, reason: string) => void; onClose: () => void;
}) {
  const [number, setNumber] = useState("");
  const [reason, setReason] = useState("");
  const debt = Number(card.money.refund_debt);
  return (
    <Modal open title="Обезличить клиента?" onClose={onClose} width={520}>
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <ul style={{ margin: 0, paddingLeft: 18, listStyle: "disc", fontSize: 13, color: "#374151", display: "grid", gap: 6 }}>
          <li>Согласие отзывается сразу: новых предложений и кэшбэка не будет.</li>
          <li>Уже начисленный кэшбэк клиент получит с ближайшей выплатой, как обычно.</li>
          <li>После этого его номер, сегмент и история покупок удаляются. Вернуть их будет нельзя.</li>
          <li>Начисления и выплаты остаются в журнале под случайным номером.</li>
        </ul>
        {debt > 0 && (
          <div style={{ fontSize: 13, color: "#92400e" }}>
            За клиентом {money(debt)} после возвратов: удержать их будет уже не из чего.
          </div>
        )}
        <Input label="Номер клиента" value={number} onChange={setNumber} required
               placeholder={card.external_id} hint="Повторите номер, чтобы не ошибиться клиентом" />
        <Input label="Основание" value={reason} onChange={setReason} required
               placeholder="Например: заявление № 128" hint="Без имени клиента: эта запись останется" />
        <div style={{ display: "flex", gap: 10 }}>
          <Button variant="danger" style={{ flex: 1 }}
                  disabled={busy || number.trim() !== card.external_id || !reason.trim()}
                  onClick={() => onConfirm(number.trim(), reason.trim())}>Обезличить</Button>
          <Button variant="secondary" onClick={onClose}>Не обезличивать</Button>
        </div>
      </div>
    </Modal>
  );
}

function Erasures({ state, rows, onRetry }: {
  state: ReturnType<typeof panelState>; rows: CustomerErasure[]; onRetry: () => void;
}) {
  const columns: TableColumn<CustomerErasure>[] = [
    { key: "customer", label: "Клиент", render: (_, e) => <span style={{ overflowWrap: "anywhere" }}>{e.customer}</span> },
    { key: "status", label: "Состояние", render: (_, e) => (
      <>
        <Pill tone={ERASURE_STATUS[e.status][0]}>{ERASURE_STATUS[e.status][1]}</Pill>
        <div style={muted}>{e.status === "WAITING" ? `Ждёт ${waitsFor(e)}` : e.finished_at && when(e.finished_at)}</div>
      </>
    ) },
    { key: "reason", label: "Основание", render: (_, e) => <span style={{ overflowWrap: "anywhere" }}>{e.reason}</span> },
    { key: "requested_at", label: "Запросил", render: (_, e) => (
      <><div>{e.requested_by_email}</div><div style={muted}>{when(e.requested_at)}</div></>
    ) },
  ];
  return (
    <Section testid="customer-erasures" title="Запросы на обезличивание" count={state === "ready" ? rows.length : undefined}
             about="Запрос создаётся из карточки клиента. Исполняет его ночная загрузка, когда клиенту выплатят начисленный кэшбэк.">
      {state === "ready"
        ? <Table columns={columns} rows={rows} />
        : <LiveStatus state={state} onRetry={onRetry} emptyText="Запросов не было"
                      errorText="Запросы не загрузились: сервер ответил ошибкой." />}
    </Section>
  );
}

function Profile({ card, mccName, notice, action }: {
  card: CustomerCard; mccName: (mcc: string) => string; notice: ReactNode; action: ReactNode;
}) {
  const [tone, consent]: [Tone, string] = card.anonymised_at ? ["idle", "Обезличен"] : CONSENT[card.consent ?? "NONE"];
  const since = card.anonymised_at ?? card.consent_at;
  const debt = Number(card.money.refund_debt);
  return (
    <div data-testid="customer-profile">
    <Card style={{ padding: 24 }}>
      {notice}
      <div style={{ display: "flex", justifyContent: "space-between", gap: 12, flexWrap: "wrap", marginBottom: 18 }}>
        <div>
          <div style={{ fontSize: 16, fontWeight: 700, color: "#0d1929", overflowWrap: "anywhere" }}>{card.external_id}</div>
          <div style={code}>{card.user_id}</div>
        </div>
        <div style={{ textAlign: "right" }}>
          <Pill tone={tone}>{consent}</Pill>
          {since && <div style={muted}>{when(since)}</div>}
        </div>
      </div>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: 18 }}>
        <Fact label="Ждёт выплаты"><strong>{money(card.money.pending)}</strong></Fact>
        <Fact label="Выплачено за всё время">{money(card.money.paid)}</Fact>
        <Fact label="Удержим после возвратов">
          <span style={{ color: debt > 0 ? "#92400e" : "#0d1929" }}>{money(debt)}</span>
        </Fact>
        <Fact label="Сегмент">{card.segment ?? "не определён"}{card.rfm_score != null && `, оценка RFM ${card.rfm_score}`}</Fact>
        <Fact label="Отключил категории">
          {card.excluded_mcc.length ? card.excluded_mcc.map(mccName).join(", ") : "нет"}
        </Fact>
      </div>
      {action}
    </Card>
    </div>
  );
}

function AccrualStatus({ accrual: a }: { accrual: CustomerAccrual }) {
  const refunded = Number(a.refunded_amount) > 0;
  const [tone, label] = {
    PENDING:   ["idle", !a.payout_date ? "Ждёт выплаты"
                  : new Date(`${a.payout_date}T00:00:00`) > new Date() ? `Выплата ${day(a.payout_date)}` : "Пора выплатить"],
    PAID:      ["ok", a.payout_date ? `Выплачено ${day(a.payout_date)}` : "Выплачено"],
    CANCELLED: ["bad", "Покупку вернули"],
  }[a.status] as [Tone, string];
  return (
    <>
      <Pill tone={tone}>{label}</Pill>
      {a.payout_register != null && (
        <div style={a.payout_refused ? { ...muted, color: "#991b1b" } : muted}>
          {a.payout_refused
            ? `Банк не зачислил (реестр № ${a.payout_register}), войдёт в следующий`
            : `Реестр № ${a.payout_register}${a.status === "PENDING" ? ", ждём зачисления" : ""}`}
        </div>
      )}
      {refunded && (
        <div style={muted}>
          {`Возврат на ${money(a.refunded_amount)}${a.last_refund_at ? `, ${when(a.last_refund_at)}` : ""}: `}
          {`кэшбэк меньше на ${money(a.refunded_cashback)}`}
        </div>
      )}
      {a.paid_amount != null && Number(a.paid_amount) > Number(a.cashback) && (
        <div style={muted}>Выплатили {money(a.paid_amount)}, разницу удержим из следующих выплат</div>
      )}
    </>
  );
}

function CardView({ card, notice, action }: { card: CustomerCard; notice: ReactNode; action: ReactNode }) {
  const { mccCategories } = useReferenceData();
  const mccName = (mcc: string) => mccCategories.find(m => m.code === mcc)?.name ?? `MCC ${mcc}`;
  const purchase = (p: { mcc_code: string; amount: string; purchased_at: string; transaction_id: string }) => (
    <>
      <div>{mccName(p.mcc_code)}, {money(p.amount)}</div>
      <div style={muted}>{when(p.purchased_at)}</div>
      <div style={code}>{p.transaction_id}</div>
    </>
  );

  const refusalColumns: TableColumn<CustomerRefusal>[] = [
    { key: "transaction_id", label: "Покупка", render: (_, r) => purchase(r) },
    { key: "campaign_name", label: "Кампания", render: (_, r) => r.campaign_name ?? "—" },
    { key: "reason", label: "Почему без кэшбэка", render: (_, r) => (
      <>
        <div>{r.reason}</div>
        {r.causes.map(cause => <div key={cause} style={muted}>{cause}</div>)}
      </>
    ) },
  ];
  const accrualColumns: TableColumn<CustomerAccrual>[] = [
    { key: "transaction_id", label: "Покупка", render: (_, a) => purchase(a) },
    { key: "campaign_name", label: "Кампания" },
    { key: "cashback", label: "Кэшбэк", align: "right", render: (_, a) => <strong style={{ whiteSpace: "nowrap" }}>{money(a.cashback)}</strong> },
    { key: "status", label: "Выплата", render: (_, a) => <AccrualStatus accrual={a} /> },
  ];
  const offerColumns: TableColumn<CustomerOffer>[] = [
    { key: "campaign_name", label: "Предложение", render: (_, o) => (
      <><div>{o.campaign_name}</div><div style={muted}>{mccName(o.mcc_code)}, {Number(o.cashback_rate).toLocaleString("ru")}%</div></>
    ) },
    { key: "status", label: "Ответ клиента", render: (_, o) => (
      <>
        <Pill tone={OFFER_STATUS[o.status][0]}>{OFFER_STATUS[o.status][1]}</Pill>
        {o.responded_at && <div style={muted}>{when(o.responded_at)}</div>}
      </>
    ) },
    { key: "offered_at", label: "Показано", render: (_, o) => <span style={{ whiteSpace: "nowrap" }}>{when(o.offered_at)}</span> },
    { key: "expires_at", label: "Действует до", render: (_, o) => <span style={{ whiteSpace: "nowrap" }}>{when(o.expires_at)}</span> },
    { key: "used_by", label: "Потрачено на покупку", render: (_, o) =>
      o.used_by ? <span style={{ ...code, marginTop: 0 }}>{o.used_by}</span> : "—" },
  ];
  const campaignColumns: TableColumn<CustomerCampaign>[] = [
    { key: "name", label: "Кампания" },
    { key: "causes", label: "Предлагаем ли клиенту", render: (_, c) => c.causes.length === 0
      ? <Pill tone="ok">Подходит</Pill>
      : c.causes.map(cause => <div key={cause}>{cause}</div>) },
  ];
  const latest = (shown: unknown[]) => shown.length >= card.rows_shown && (
    <div style={{ ...muted, marginTop: 12 }}>Показаны последние {card.rows_shown}</div>
  );

  return (
    <>
      <Profile card={card} mccName={mccName} notice={notice} action={action} />

      <Section testid="customer-refusals" title="Покупки без кэшбэка" count={card.refusals.length + card.waiting.length}
               about="Покупки, на которые было предложение, но кэшбэк не начислен. Если покупки нет ни здесь, ни в начислениях, на неё не было предложения: сверьте даты в списке предложений ниже. Одно предложение — одна покупка.">
        {card.waiting.map(w => (
          <div key={`${w.kind}:${w.transaction_id}`} style={{
            background: "#fffbeb", border: "1px solid #fcd34d", borderRadius: 10,
            padding: "10px 14px", fontSize: 13, color: "#92400e", marginBottom: 12,
          }}>
            Покупка <span style={{ overflowWrap: "anywhere" }}>{w.transaction_id ?? "без номера"}</span> ждёт решения администратора
            на странице «Операции» с {when(w.since)}
          </div>
        ))}
        {card.refusals.length > 0 ? <Table columns={refusalColumns} rows={card.refusals} />
          : card.waiting.length === 0 && <LiveStatus state="empty" emptyText="Отказов не было" />}
        {latest(card.refusals)}
      </Section>

      <Section testid="customer-accruals" title="Начисления и выплаты" count={card.accruals.length}
               about="Кэшбэк выплачивается 1-го числа месяца, следующего за месяцем покупки.">
        {card.accruals.length === 0
          ? <LiveStatus state="empty" emptyText="Начислений не было" />
          : <Table columns={accrualColumns} rows={card.accruals} />}
        {latest(card.accruals)}
      </Section>

      <Section testid="customer-offers" title="Предложения" count={card.offers.length}
               about="Кэшбэк положен за покупку, сделанную после принятия предложения и до конца его срока.">
        {card.offers.length === 0
          ? <LiveStatus state="empty" emptyText="Предложений не было" />
          : <Table columns={offerColumns} rows={card.offers} />}
        {latest(card.offers)}
      </Section>

      <Section testid="customer-campaigns" title="Действующие кампании" count={card.campaigns.length}
               about="Какие кампании сейчас предлагают клиенту, а какие нет и почему.">
        {card.campaigns.length === 0
          ? <LiveStatus state="empty" emptyText="Действующих кампаний нет" />
          : <Table columns={campaignColumns} rows={card.campaigns} />}
      </Section>
    </>
  );
}

// ── Страница ──────────────────────────────────────────────────────────────────
function Customers({ isLive, isAdmin }: { isLive: boolean; isAdmin: boolean }) {
  const [input, setInput] = useState("");
  const [number, setNumber] = useState("");
  const [demo, setDemo] = useState(demoCard);
  const [erasing, setErasing] = useState(false);
  const query = useCustomerCard(number, isLive);

  const missing = isLive ? httpStatus(query.error) === 404 : number !== "" && number !== DEMO_NUMBER;
  const state = isLive ? panelState(query, () => false) : "ready";
  const card = missing ? undefined : isLive ? query.data : number ? demo : undefined;

  const erasures = useErasures(isLive && isAdmin && !card);
  const erasure = useErasureMutations();
  const busy = erasure.request.isPending || erasure.cancel.isPending;

  // Отказ сервера показывает общий обработчик ошибок клиента API.
  function requestErasure(customer: CustomerCard, typed: string, reason: string) {
    if (isLive) {
      erasure.request.mutate({ userId: customer.user_id, number: typed, reason }, { onSettled: () => setErasing(false) });
      return;
    }
    setDemo({
      ...customer, consent: "REVOKED", consent_at: ago(0),
      erasure: { request_id: "demo-erasure", status: "WAITING", customer: customer.external_id, reason,
                 requested_by_email: "admin@bank.ru", requested_at: ago(0), finished_at: null, waits_for: ["payout", "operations"] },
    });
    setErasing(false);
  }
  function cancelErasure(customer: CustomerCard) {
    if (isLive) erasure.cancel.mutate(customer.user_id);
    else setDemo({ ...customer, erasure: null });
  }

  function search(event: FormEvent) {
    event.preventDefault();
    const wanted = input.trim();
    // Тот же номер ещё раз — обновить карточку.
    if (wanted && wanted === number && isLive) void query.refetch();
    setNumber(wanted);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 20, maxWidth: 1400 }}>
      <Card style={{ padding: 24 }}>
        <form onSubmit={search} style={{ display: "flex", gap: 10, alignItems: "flex-end", flexWrap: "wrap" }}>
          <div style={{ flex: "1 1 320px", maxWidth: 520 }}>
            <Input label="Номер клиента" value={input} onChange={setInput}
                   placeholder={isLive ? "Номер в банке или UUID в системе" : `В демо есть один клиент: ${DEMO_NUMBER}`} />
          </div>
          <Button disabled={!input.trim() || (isLive && query.isFetching)}>Найти</Button>
        </form>
        <div style={{ ...muted, marginTop: 10 }}>Это личные данные клиента: каждый просмотр записывается с вашим именем.</div>
      </Card>

      {missing && <LiveStatus state="empty" emptyText={`Клиента с номером «${number}» нет`} />}
      {number !== "" && !missing && state !== "ready" && (
        <LiveStatus state={state} onRetry={() => query.refetch()}
                    errorText="Карточка не загрузилась: сервер ответил ошибкой." />
      )}
      {card && (
        <CardView
          card={card}
          notice={card.erasure && (
            <ErasureNotice erasure={card.erasure} busy={busy} onCancel={isAdmin ? () => cancelErasure(card) : undefined} />
          )}
          action={isAdmin && !card.erasure && !card.anonymised_at && (
            <div style={{ marginTop: 18, paddingTop: 16, borderTop: "1px solid #f1f5f9" }}>
              <Button variant="danger" size="sm" onClick={() => setErasing(true)}>Обезличить по заявлению</Button>
            </div>
          )}
        />
      )}
      {card && erasing && (
        <ErasureModal card={card} busy={busy} onClose={() => setErasing(false)}
                      onConfirm={(typed, reason) => requestErasure(card, typed, reason)} />
      )}
      {isAdmin && !card && (
        <Erasures rows={isLive ? erasures.data ?? [] : demo.erasure ? [demo.erasure] : []}
                  state={isLive ? panelState(erasures, rows => rows.length === 0) : demo.erasure ? "ready" : "empty"}
                  onRetry={() => void erasures.refetch()} />
      )}
    </div>
  );
}

export default Customers;
