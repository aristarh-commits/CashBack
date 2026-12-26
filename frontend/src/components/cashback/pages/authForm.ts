// Общее для экранов входа и смены пароля: стили полей и текст ответа 429.
import type { CSSProperties } from "react";
import type { AxiosError } from "axios";

export const authInputStyle: CSSProperties = {
  width: "100%", boxSizing: "border-box", padding: "11px 14px",
  border: "1px solid #e2e8f0", borderRadius: 10, fontSize: 14,
  fontFamily: "inherit", outline: "none", color: "#0d1929",
  background: "white",
};

export const authLabelStyle: CSSProperties = {
  fontSize: 12, fontWeight: 600, color: "#374151", display: "block", margin: "16px 0 6px",
};

/** Одноразовый код: столько цифр показывает приложение-аутентификатор. */
export const CODE_LENGTH = 6;

/** «Повторите через N мин» из Retry-After (секунды) ответа 429. */
export function retryAfterText(err: unknown): string {
  const header = (err as AxiosError | undefined)?.response?.headers?.["retry-after"];
  const secs = parseInt(String(header ?? ""), 10);
  if (!Number.isFinite(secs) || secs <= 0) return "Повторите попытку позже.";
  return secs < 60
    ? `Повторите через ${secs} с.`
    : `Повторите через ${Math.ceil(secs / 60)} мин.`;
}
