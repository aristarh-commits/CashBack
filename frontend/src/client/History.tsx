import { useQuery } from "@tanstack/react-query";
import { BanknoteArrowDown, Undo2 } from "lucide-react";
import {
  getHistory, getMessages, HISTORY_DAYS, type HistoryItem, type PayoutMessage,
  type RefundMessage, type Refusal,
} from "./api";
import { arrived, calendarDay, day, money, plural } from "./format";
import type { TabProps } from "./Home";
import { refusalText } from "./reasons";
import { CategoryMark, Empty, Failure, Skeleton } from "./ui";

function status(item: HistoryItem): string {
  const when = item.payout_date ? ` ${calendarDay(item.payout_date).text}` : "";
  if (item.status === "CANCELLED") return "Покупку вернули";
  if (item.status === "PAID") return `Выплачено${when}`;
  if (!item.payout_date) return "Ждёт выплаты";
  return arrived(item.payout_date) ? "Переводим" : `Придёт${when}`;
}

function Purchase({ item }: { item: HistoryItem }) {
  const refunded = Number(item.refunded_amount) > 0 && item.status !== "CANCELLED";
  return (
    <li className={`purchase ${item.status.toLowerCase()}`}>
      <CategoryMark mcc={item.mcc_code} />
      <div>
        <h3>{item.category_name}</h3>
        <p>Покупка на {money(item.transaction_amount)}</p>
        <p>{day(item.accrued_at)}</p>
        {refunded && <p>Вернули {money(item.refunded_amount)}, кэшбэк уменьшен</p>}
      </div>
      <div className="earned">
        <b>{Number(item.cashback_amount) > 0 && "+"}{money(item.cashback_amount)}</b>
        <small>{status(item)}</small>
      </div>
    </li>
  );
}

function RefusedPurchase({ item }: { item: Refusal }) {
  return (
    <li className="purchase refused">
      <CategoryMark mcc={item.mcc_code} />
      <div>
        <h3>{item.category_name}</h3>
        <p>Покупка на {money(item.transaction_amount)}, {day(item.purchased_at)}</p>
        <p className="reason">{refusalText(item)}</p>
      </div>
    </li>
  );
}

function Message({ message: m }: { message: PayoutMessage | RefundMessage }) {
  const paid = m.type === "cashback_paid";
  return (
    <li className="message">
      <span className="mark" aria-hidden>
        {paid ? <BanknoteArrowDown size={20} strokeWidth={1.8} />
              : <Undo2 size={20} strokeWidth={1.8} />}
      </span>
      <div>
        {paid ? (
          <p><b>Пришёл кэшбэк {money(m.amount)}</b> за {m.purchases}{" "}
            {plural(m.purchases, "покупку", "покупки", "покупок")}.</p>
        ) : (
          <p>
            <b>Вы вернули {money(m.refunded_amount)}</b> за покупку «{m.category_name}», поэтому
            кэшбэк стал меньше на {money(m.cancelled_cashback)}.
            {Number(m.to_withhold) > 0
              && ` Он уже был выплачен: ${money(m.to_withhold)} вычтем из следующих выплат.`}
          </p>
        )}
        <small>{day(m.delivered_at)}</small>
      </div>
    </li>
  );
}

export function History({ session }: TabProps) {
  const messages = useQuery({
    queryKey: ["messages", session.userId], queryFn: () => getMessages(session),
  });
  const history = useQuery({
    queryKey: ["history", session.userId], queryFn: () => getHistory(session),
  });
  return (
    <>
      {messages.isError && (
        <Failure text="Не удалось загрузить сообщения." onRetry={() => messages.refetch()} />
      )}
      {!!messages.data?.length && (
        <section>
          <h2>Сообщения</h2>
          <ul className="rows">
            {messages.data.map(m => (
              <Message key={m.type === "cashback_paid" ? m.payout_month : m.transaction_id}
                       message={m} />
            ))}
          </ul>
        </section>
      )}
      <section>
        <h2>Начисления <small>за {HISTORY_DAYS} дней</small></h2>
        {history.isPending && <Skeleton rows={5} />}
        {history.isError && (
          <Failure text="Не удалось загрузить историю." onRetry={() => history.refetch()} />
        )}
        {history.data && (history.data.items.length > 0 ? (
          <ul className="rows">
            {history.data.items.map(i => <Purchase key={i.accrual_id} item={i} />)}
          </ul>
        ) : (
          <Empty>
            Здесь появится кэшбэк за покупки. Примите предложение и оплатите картой покупку
            в его категории.
          </Empty>
        ))}
      </section>
      {!!history.data?.refusals.length && (
        <section>
          <h2>Без кэшбэка</h2>
          <p className="lead">Покупки в категориях принятых предложений, за которые кэшбэк не положен.</p>
          <ul className="rows">
            {history.data.refusals.map(r => <RefusedPurchase key={r.transaction_id} item={r} />)}
          </ul>
        </section>
      )}
    </>
  );
}
