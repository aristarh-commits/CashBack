// Настройка одноразового кода входа: показывается вместо приложения, пока
// сервер принимает токен только на /auth/me и /auth/code/*. Дальше код из
// приложения-аутентификатора нужен при каждом входе.
import { useState } from "react";
import type { FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { QRCodeSVG } from "qrcode.react";
import { authApi } from "@/features/auth/api/authApi";
import { httpStatus } from "@/shared/api/client";
import { AuthCard, AuthCodeInput, AuthError, AuthSecondary, AuthSubmit } from "./Login";
import { CODE_LENGTH, authLabelStyle, retryAfterText } from "./authForm";

function confirmErrorText(err: unknown): string {
  const status = httpStatus(err);
  if (status === 422) return "Код не подошёл. Проверьте, что время на телефоне точное, и введите новый";
  if (status === 429) return `Слишком много попыток. ${retryAfterText(err)}`;
  if (status === 409) return "Настройка устарела — обновите страницу и начните заново";
  return "Не удалось проверить код — сервис недоступен";
}

function LoginCode({ email, onDone, onLogout }: {
  email: string; onDone: () => Promise<void>; onLogout: () => void;
}) {
  // Каждый запрос выдаёт новый ключ, и отсканированный перестал бы подходить:
  // сам запрос не повторяется, а ключ не остаётся в кэше.
  const setup = useQuery({
    queryKey: ["login-code-setup"],
    queryFn: authApi.startLoginCode,
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
    refetchOnReconnect: false,
  });
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (code.length !== CODE_LENGTH || busy) return;
    setBusy(true);
    setError(null);
    try {
      await authApi.confirmLoginCode(code);
    } catch (err) {
      setError(confirmErrorText(err));
      setCode("");
      setBusy(false);
      return;
    }
    try {
      await onDone();
    } catch {
      setError("Код настроен, но профиль не загрузился — войдите заново");
    }
    setBusy(false);
  }

  return (
    <AuthCard subtitle="Вход с одноразовым кодом" onSubmit={submit}>
      <div style={{ fontWeight: 700, fontSize: 16, color: "#0d1929", marginBottom: 6 }}>Настройте код входа</div>
      <div style={{ fontSize: 13, color: "#64748b", lineHeight: 1.5 }}>
        Отсканируйте QR-код приложением-аутентификатором на телефоне. Код из него
        понадобится при каждом входе <strong>{email}</strong>.
      </div>

      {setup.isPending && (
        <div style={{ padding: "40px 0", textAlign: "center", fontSize: 13, color: "#94a3b8" }}>Готовим ключ…</div>
      )}
      {setup.isError && (
        <>
          <AuthError>Не удалось получить ключ — сервис недоступен</AuthError>
          <AuthSecondary onClick={() => setup.refetch()}>Повторить</AuthSecondary>
        </>
      )}
      {setup.data && (
        <>
          <div style={{ display: "flex", justifyContent: "center", margin: "18px 0 12px" }}>
            <QRCodeSVG value={setup.data.uri} size={176} marginSize={2} title="QR-код для приложения-аутентификатора" />
          </div>
          <div style={{ fontSize: 12, color: "#64748b", textAlign: "center", lineHeight: 1.6 }}>
            Камеры нет — введите ключ вручную:<br />
            <span data-testid="login-code-secret" style={{ fontFamily: "'JetBrains Mono', monospace", color: "#0d1929" }}>
              {setup.data.secret.match(/.{1,4}/g)?.join(" ")}
            </span>
          </div>
          <label style={authLabelStyle}>Код из приложения</label>
          <AuthCodeInput value={code} onChange={setCode} />
          {error && <AuthError>{error}</AuthError>}
          <AuthSubmit busy={busy} disabled={code.length !== CODE_LENGTH}>
            {busy ? "Проверка…" : "Подтвердить"}
          </AuthSubmit>
        </>
      )}
      <AuthSecondary onClick={onLogout}>Выйти</AuthSecondary>
    </AuthCard>
  );
}

export default LoginCode;
