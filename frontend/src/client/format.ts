/** Деньги и даты для клиента. Суммы API — строки с копейками. */
const whole = new Intl.NumberFormat("ru-RU", {
  style: "currency", currency: "RUB", maximumFractionDigits: 0,
});
const exact = new Intl.NumberFormat("ru-RU", {
  style: "currency", currency: "RUB", minimumFractionDigits: 2,
});

/** «1 200 ₽», а с копейками — «1 200,50 ₽». */
export function money(value: string | number): string {
  const amount = Number(value);
  return (Number.isInteger(amount) ? whole : exact).format(amount);
}

/** Ставка API — «3.5%»; по-русски дробь пишут через запятую. */
export const percent = (rate: string) => rate.replace(".", ",");

const dayMonth = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "long" });
const time = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });

/** «2 января» — по часам клиента. */
export const day = (iso: string) => dayMonth.format(new Date(iso));

/** «2 января, 14:30». */
export const moment = (iso: string) => `${day(iso)}, ${time.format(new Date(iso))}`;

/** Дата без времени (`2027-01-01`): тот же день в любом часовом поясе. */
export function calendarDay(date: string): { day: number; month: string; text: string } {
  const [year, month, dayOfMonth] = date.split("-").map(Number);
  const local = new Date(year, month - 1, dayOfMonth);
  return {
    day: dayOfMonth,
    month: new Intl.DateTimeFormat("ru-RU", { month: "short" }).format(local).replace(".", ""),
    text: dayMonth.format(local),
  };
}

/** Срок выплаты наступил, а кэшбэк ещё не выплачен: банк переводит деньги. */
export const arrived = (date: string) => new Date(`${date}T00:00:00`) <= new Date();

/** Форма слова: `plural(5, "покупку", "покупки", "покупок")`. */
export function plural(count: number, one: string, few: string, many: string): string {
  const form = new Intl.PluralRules("ru-RU").select(count);
  return form === "one" ? one : form === "few" ? few : many;
}
