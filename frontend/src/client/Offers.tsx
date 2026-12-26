import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, getOffers, pickNewOffers, respond, type Answer, type Offer } from "./api";
import { day, moment, money, percent } from "./format";
import type { TabProps } from "./Home";
import { Payout } from "./Payout";
import { PROBLEMS } from "./reasons";
import type { Session } from "./session";
import { CategoryMark, Empty, Failure, Skeleton } from "./ui";

/**
 * Новые предложения подбираются один раз за открытие страницы: каждый подбор
 * расходует дневной предел показов. Показывается же список «всё, что действует
 * сейчас» — вместе с теми, на которые клиент не ответил в прошлый раз.
 */
function useOffers(session: Session) {
  const picked = useQuery({
    queryKey: ["picked", session.userId],
    queryFn: () => pickNewOffers(session),
    staleTime: Infinity, gcTime: Infinity, retry: false,
  });
  const offers = useQuery({
    queryKey: ["offers", session.userId, picked.dataUpdatedAt],
    queryFn: () => getOffers(session),
    enabled: !picked.isFetching,
    placeholderData: previous => previous,
  });
  const order = picked.data ?? [];
  const place = (offer: Offer) => {
    const index = order.indexOf(offer.recommendation_id);
    return index < 0 ? order.length : index;
  };
  const accepted = offers.data?.accepted ?? [];
  return {
    picked,
    offers,
    open: [...(offers.data?.open ?? [])].sort((a, b) => place(a) - place(b)),
    working: accepted.filter(o => !o.problem),
    broken: accepted.filter(o => o.problem),
  };
}

function refusal(error: Error): string {
  if (error instanceof ApiError) {
    if (error.status === 410) return "Срок этого предложения закончился.";
    if (error.status === 409) {
      if (error.detail.startsWith("another accepted offer")) {
        return "В этой категории у вас уже действует предложение.";
      }
      return error.detail.startsWith("the campaign of this offer")
        ? "Принять уже нельзя: акция сейчас недоступна."
        : "На это предложение вы уже ответили.";
    }
    if (error.status === 404) return "Этого предложения больше нет.";
  }
  return "Не получилось сохранить ответ. Попробуйте ещё раз.";
}

/** Пределы: больше этого не заплатят. */
function limits(offer: Offer): string | null {
  const { max_cashback_per_purchase: purchase, max_cashback_per_month: month } = offer;
  const parts = [purchase && `${money(purchase)} за покупку`, month && `${money(month)} в месяц`]
    .filter(Boolean);
  return parts.length ? `Не больше ${parts.join(" и ")}` : null;
}

function OpenOffer({ offer, busy, onAnswer }: {
  offer: Offer; busy: boolean; onAnswer: (action: Answer) => void;
}) {
  const cap = limits(offer);
  return (
    <li className="offer">
      <div className="offer-head">
        <CategoryMark mcc={offer.mcc_code} />
        <h3>{offer.category_name}<small>{offer.campaign_name}</small></h3>
        <span className="rate">{percent(offer.cashback_rate)}</span>
      </div>
      <p>
        На одну покупку{offer.min_purchase_amount && ` от ${money(offer.min_purchase_amount)}`}.
        {cap && ` ${cap}.`}
      </p>
      <p className="term">До {moment(offer.expires_at)}</p>
      <div className="answers">
        <button type="button" className="primary" disabled={busy}
                onClick={() => onAnswer("ACCEPTED")}>Принять</button>
        <button type="button" className="plain" disabled={busy}
                onClick={() => onAnswer("SNOOZE")}>Позже</button>
        <button type="button" className="plain" disabled={busy}
                onClick={() => onAnswer("DECLINED")}>Не интересно</button>
      </div>
    </li>
  );
}

function AcceptedOffer({ offer }: { offer: Offer }) {
  const cap = limits(offer);
  return (
    <li className={offer.problem ? "offer broken" : "offer accepted"}>
      <div className="offer-head">
        <CategoryMark mcc={offer.mcc_code} />
        <h3>{offer.category_name}<small>{offer.campaign_name}</small></h3>
        <span className="rate">{percent(offer.cashback_rate)}</span>
      </div>
      {offer.problem ? <p>{PROBLEMS[offer.problem]}</p> : (
        <p>
          Оплатите картой одну покупку
          {offer.min_purchase_amount && ` от ${money(offer.min_purchase_amount)}`} до{" "}
          {moment(offer.expires_at)}.{cap && ` ${cap}.`}
        </p>
      )}
    </li>
  );
}

export function Offers({ session, notify }: TabProps) {
  const queryClient = useQueryClient();
  const { picked, offers, open, working, broken } = useOffers(session);

  const answer = useMutation({
    mutationFn: ({ offer, action }: { offer: Offer; action: Answer }) =>
      respond(session, offer.recommendation_id, action),
    onSuccess: ({ snooze_until: until }, { offer, action }) => {
      if (action === "ACCEPTED") {
        notify(`Готово: ${percent(offer.cashback_rate)} на покупку в категории «${offer.category_name}».`);
      } else if (action === "SNOOZE") {
        notify(until ? `Напомним ${day(until)}.` : "Напомним позже.");
      } else {
        notify("Хорошо, это предложение больше не покажем.");
      }
    },
    onError: error => notify(refusal(error), true),
    // И после отказа: предложение могло закончиться, пока страница была открыта.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["offers", session.userId] }),
  });

  return (
    <>
      <Payout session={session} />
      {offers.isError && !offers.data ? (
        <Failure text="Не удалось загрузить предложения." onRetry={() => offers.refetch()} />
      ) : !offers.data ? (
        <Skeleton rows={3} />
      ) : (
        <>
          {[["Действуют сейчас", working] as const, ["Сейчас не действуют", broken] as const]
            .map(([title, accepted]) => accepted.length > 0 && (
              <section key={title}>
                <h2>{title}</h2>
                <ul className="offers">
                  {accepted.map(o => <AcceptedOffer key={o.recommendation_id} offer={o} />)}
                </ul>
              </section>
            ))}
          <section>
            <h2>Для вас</h2>
            {open.length > 0 && (
              <p className="lead">
                Примите предложение до покупки: за сделанные раньше кэшбэк не начислим.
              </p>
            )}
            {picked.isError && (
              <Failure text="Новые предложения сейчас не подобрать."
                       onRetry={() => picked.refetch()} />
            )}
            {open.length > 0 ? (
              <ul className="offers">
                {open.map(o => (
                  <OpenOffer key={o.recommendation_id} offer={o} busy={answer.isPending}
                             onAnswer={action => answer.mutate({ offer: o, action })} />
                ))}
              </ul>
            ) : !picked.isError && (
              <Empty>Новых предложений пока нет. Загляните позже.</Empty>
            )}
          </section>
        </>
      )}
    </>
  );
}
