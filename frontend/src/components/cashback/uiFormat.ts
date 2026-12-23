// Подписи и форматирование, общие для UI-примитивов и страниц.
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
