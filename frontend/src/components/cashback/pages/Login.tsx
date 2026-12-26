// Страница входа (фаза 15) — показывается только в live-режиме,
// когда backend отвечает и требует JWT. Демо-режим работает без логина.
// Этап B: никаких подсказок с учётными данными — пароль bootstrap-админа
// задаёт оператор (ADMIN_BOOTSTRAP_PASSWORD) или он печатается один раз.
import { useState } from "react";
import type { FormEvent, ReactNode } from "react";
import { LOGIN_CODE_INVALID, LOGIN_CODE_REQUIRED } from "@/features/auth/api/authApi";
import { httpDetail, httpStatus } from "@/shared/api/client";
import { CODE_LENGTH, authInputStyle, authLabelStyle, retryAfterText } from "./authForm";

/** Карточка экранов входа, смены пароля и настройки кода. */
export function AuthCard({ subtitle, onSubmit, children }: {
  subtitle: string; onSubmit: (e: FormEvent) => void; children: ReactNode;
}) {
  return (
    <div style={{
      minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center",
      background: "linear-gradient(135deg, #0d1929 0%, #0f2040 60%, #16305e 100%)",
      fontFamily: "'Inter', sans-serif", padding: 20,
    }}>
      <form onSubmit={onSubmit} style={{
        width: 380, background: "white", borderRadius: 16, padding: "36px 32px",
        boxShadow: "0 24px 64px rgba(0,0,0,0.35)",
      }}>
        {/* Logo */}
        <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 24 }}>
          <div style={{
            width: 42, height: 42, borderRadius: 12,
            background: "oklch(0.65 0.18 230)",
            display: "flex", alignItems: "center", justifyContent: "center",
          }}>
            <svg width="22" height="22" viewBox="0 0 20 20" fill="none">
              <path d="M3 10C3 6.686 6.134 4 10 4s7 2.686 7 6-3.134 6-7 6H3" stroke="white" strokeWidth="1.8" strokeLinecap="round"/>
              <path d="M7 10h6M10 7v6" stroke="white" strokeWidth="1.8" strokeLinecap="round"/>
            </svg>
          </div>
          <div>
            <div style={{ fontWeight: 700, fontSize: 17, color: "#0d1929" }}>CashBack Admin</div>
            <div style={{ fontSize: 12, color: "#8896a8" }}>{subtitle}</div>
          </div>
        </div>
        {children}
      </form>
    </div>
  );
}

export function AuthError({ children }: { children: ReactNode }) {
  return (
    <div role="alert" style={{
      marginTop: 14, padding: "10px 12px", borderRadius: 8, fontSize: 13,
      background: "#fef2f2", border: "1px solid #fca5a5", color: "#dc2626",
    }}>{children}</div>
  );
}

export function AuthSubmit({ busy, disabled, children }: {
  busy: boolean; disabled: boolean; children: ReactNode;
}) {
  return (
    <button type="submit" disabled={busy || disabled} style={{
      width: "100%", marginTop: 20, padding: "12px 0", borderRadius: 10,
      border: "none", cursor: busy ? "wait" : "pointer",
      background: "oklch(0.55 0.18 230)", color: "white",
      fontSize: 14, fontWeight: 700, fontFamily: "inherit",
      opacity: busy || disabled ? 0.6 : 1, transition: "opacity 0.15s",
    }}>{children}</button>
  );
}

/** Вторая кнопка карточки: выйти, повторить. */
export function AuthSecondary({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return (
    <button type="button" onClick={onClick} style={{
      width: "100%", marginTop: 10, padding: "10px 0", borderRadius: 10,
      border: "1px solid #e2e8f0", background: "white", color: "#64748b",
      fontSize: 13, fontWeight: 600, fontFamily: "inherit", cursor: "pointer",
    }}>{children}</button>
  );
}

export function AuthCodeInput({ value, onChange }: {
  value: string; onChange: (code: string) => void;
}) {
  return (
    <input
      value={value} aria-label="Код из приложения" autoFocus
      inputMode="numeric" autoComplete="one-time-code" placeholder="123456"
      // «123 456» из буфера обмена — тоже код.
      onChange={e => onChange(e.target.value.replace(/\D/g, "").slice(0, CODE_LENGTH))}
      style={{
        ...authInputStyle, textAlign: "center", fontSize: 20, letterSpacing: "0.3em",
        fontFamily: "'JetBrains Mono', monospace",
      }}
    />
  );
}

function loginErrorText(err: unknown): string {
  const status = httpStatus(err);
  if (httpDetail(err) === LOGIN_CODE_INVALID) return "Код не подошёл — дождитесь следующего и введите его";
  if (status === 401) return "Неверный email или пароль";
  if (status === 429) return `Слишком много попыток входа. ${retryAfterText(err)}`;
  return "Сервис входа недоступен — попробуйте позже";
}

function Login({ onLogin }: {
  onLogin: (email: string, password: string, code?: string) => Promise<void>;
}) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  // null — код не спрашивали: он нужен не всем и только после верного пароля.
  const [code, setCode] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const ready = !!email && !!password && (code === null || code.length === CODE_LENGTH);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!ready || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onLogin(email.trim().toLowerCase(), password, code ?? undefined);
    } catch (err) {
      const askForCode = httpDetail(err) === LOGIN_CODE_REQUIRED;
      if (!askForCode) setError(loginErrorText(err));
      if (askForCode || code !== null) setCode("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthCard subtitle="Вход в панель управления" onSubmit={submit}>
      <label style={{ ...authLabelStyle, margin: "0 0 6px" }}>Email</label>
      <input style={authInputStyle} type="email" value={email} autoComplete="username"
             onChange={e => { setEmail(e.target.value); setCode(null); }} placeholder="name@bank.ru" />

      <label style={authLabelStyle}>Пароль</label>
      <input style={authInputStyle} type="password" value={password} autoComplete="current-password"
             onChange={e => setPassword(e.target.value)} placeholder="••••••••" />

      {code !== null && (
        <>
          <label style={authLabelStyle}>Код из приложения-аутентификатора</label>
          <AuthCodeInput value={code} onChange={setCode} />
          <div style={{ marginTop: 6, fontSize: 12, color: "#94a3b8" }}>
            Нет доступа к телефону — попросите администратора сбросить код.
          </div>
        </>
      )}

      {error && <AuthError>{error}</AuthError>}

      <AuthSubmit busy={busy} disabled={!ready}>
        {busy ? "Вход…" : "Войти"}
      </AuthSubmit>
    </AuthCard>
  );
}

export default Login;
