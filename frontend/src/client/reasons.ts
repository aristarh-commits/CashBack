/** Почему кэшбэка нет — словами для клиента. Коды объяснены в схемах mobile_api. */
import type { Offer, Refusal } from "./api";
import { money } from "./format";

type Problem = NonNullable<Offer["problem"]>;

/** Принятое предложение, за которое сейчас не заплатят. */
export const PROBLEMS: Record<Problem, string> = {
  no_consent: "Не сработает: вы отозвали согласие на персональные предложения.",
  campaign_stopped: "Не сработает: банк остановил эту акцию.",
  budget_spent: "Не сработает: у акции закончился бюджет.",
  monthly_cap: "В этом месяце не сработает: вы уже получили весь кэшбэк этой акции.",
  daily_limit: "Сегодня не сработает: у акции закончился дневной лимит.",
  not_suitable: "Не сработает: условия акции вам больше не подходят.",
};

const REFUSALS: Record<Exclude<Refusal["reason"], "amount_too_small">, string> = {
  no_consent: "Вы отозвали согласие на персональные предложения.",
  campaign_stopped: "Банк остановил эту акцию.",
  budget_spent: "У акции закончился бюджет.",
  monthly_cap: "Вы уже получили весь кэшбэк этой акции за месяц.",
  daily_limit: "У акции закончился лимит на этот день.",
  not_suitable: "Условия акции вам не подошли.",
  offer_expired: "К этому времени предложение закончилось.",
  accepted_later: "Вы приняли предложение уже после покупки.",
  refunded: "Покупку вернули.",
  no_cashback: "По условиям акции за неё ничего не положено.",
  other: "Предложение к ней не подошло. Подробности подскажет поддержка банка.",
};

/** Покупка, за которую кэшбэк не начислили. */
export function refusalText({ reason, min_purchase_amount: minimum }: Refusal): string {
  if (reason !== "amount_too_small") return REFUSALS[reason];
  return minimum ? `Кэшбэк — за покупку от ${money(minimum)}.` : "Покупка слишком маленькая.";
}
