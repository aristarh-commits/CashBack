/** Главное о деньгах: когда придёт ближайшая выплата и сколько. */
import { useQuery } from "@tanstack/react-query";
import { getBalance } from "./api";
import { arrived, calendarDay, money } from "./format";
import type { Session } from "./session";
import { Failure, Skeleton } from "./ui";

export function Payout({ session }: { session: Session }) {
  const balance = useQuery({
    queryKey: ["balance", session.userId], queryFn: () => getBalance(session),
  });
  if (balance.isPending) return <Skeleton rows={1} />;
  if (balance.isError) {
    return <Failure text="Не удалось узнать сумму выплаты." onRetry={() => balance.refetch()} />;
  }
  const { upcoming_payouts: payouts, refund_debt: debt, paid_amount: paid } = balance.data;
  const [next, ...later] = payouts;
  const date = next && calendarDay(next.payout_date);
  const onTheWay = !!next && arrived(next.payout_date);
  const owed = Number(debt) > 0; // суммы выплат API отдаёт уже без него
  return (
    <section className="payout" aria-label="Ближайшая выплата">
      <div className="leaf" aria-hidden>
        <span>{date ? date.month : "каждое"}</span>
        <b>{date ? date.day : 1}</b>
      </div>
      <div className="payout-text">
        {next && date ? (
          <>
            <p>
              {onTheWay ? "Переводим, придёт в ближайшие дни" : `Придёт ${date.text}`}
              {owed && ", за вычетом возвратов"}
            </p>
            <strong>{money(next.amount)}</strong>
            {later.map(p => (
              <p key={p.payout_date}>и {money(p.amount)} — {calendarDay(p.payout_date).text}</p>
            ))}
          </>
        ) : (
          <>
            <p>Кэшбэк приходит 1-го числа</p>
            <strong className="quiet">Пока ничего не накоплено</strong>
          </>
        )}
      </div>
      <dl>
        <div><dt>Выплачено за всё время</dt><dd>{money(paid)}</dd></div>
        {owed && <div><dt>Вычтем за возвращённые покупки</dt><dd>{money(debt)}</dd></div>}
      </dl>
    </section>
  );
}
