// Подписи и форматирование, общие для UI-примитивов и страниц.
import type { UiEffect } from "@/shared/api/adapters";
import type { Period } from "@/shared/model";

export const STATUS_CONFIG = {
  active:    { label: "Активна",        bg: "#dcfce7", color: "#16a34a", dot: "#16a34a" },
  paused:    { label: "Приостановлена", bg: "#fef9c3", color: "#ca8a04", dot: "#ca8a04" },
  completed: { label: "Завершена",      bg: "#f1f5f9", color: "#64748b", dot: "#94a3b8" },
  draft:     { label: "Черновик",       bg: "#f0f7ff", color: "#3b82f6", dot: "#3b82f6" },
};

/** Подпись тренда для выбранного периода: «vs пред. 30 дн.» (B11). */
export function trendLabel(period: Period): string {
  const days = { "7d": 7, "30d": 30, "90d": 90 }[period];
  return days ? `vs пред. ${days} дн.` : "vs пред. период";
}

/** Значение тренда: null — «—» (база мала), больше 999 % — «>999%» (B11). */
export function formatTrend(trend: number | null | undefined): string {
  if (trend == null || !Number.isFinite(trend)) return "—";
  const abs = Math.abs(trend);
  return abs > 999 ? ">999%" : `${abs}%`;
}

const oneDigit = (n: number) => n.toLocaleString("ru", { maximumFractionDigits: 1 });

/** Эффект кампании одной строкой — для карточки и таблицы; hint — что это значит. */
export function effectSummary(effect?: UiEffect): { text: string; hint: string; proven: boolean } {
  switch (effect?.state) {
    case "positive":
      return {
        text: effect.extraPerRuble === null ? "есть прирост" : `+${oneDigit(effect.extraPerRuble)} ₽ на 1 ₽`,
        hint: "Дополнительных покупок на 1 ₽ кэшбэка: сравнение с контрольной группой",
        proven: true,
      };
    case "negative":
      return { text: "покупок меньше", hint: "Клиенты с предложениями покупают меньше контрольной группы", proven: false };
    case "unclear":
      return { text: "не доказан", hint: "Разница с контрольной группой — в пределах погрешности", proven: false };
    case "collecting":
      return { text: "копим данные", hint: "Покупок пока мало, чтобы сравнить группы. Считается каждую ночь", proven: false };
    case "no_control":
      return { text: "—", hint: "Эффект не измеряется: нет контрольной группы", proven: false };
    default:
      return { text: "—", hint: "Эффекта пока нет: кампания не запускалась", proven: false };
  }
}

export const money = (value: string | number) =>
  `${Number(value).toLocaleString("ru", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
export const when = (iso: string) => new Date(iso).toLocaleString("ru", {
  day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
});
/** «2027-01-01» → «1 января»: дата без времени, часовой пояс ни при чём. */
export const calendarDay = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString("ru", {
  day: "numeric", month: "long",
});

// Мелкие подписи и номера в таблицах.
export const muted = { fontSize: 11, color: "#8896a8", marginTop: 3 };
export const code = { ...muted, fontFamily: "'JetBrains Mono', monospace", overflowWrap: "anywhere" as const };
