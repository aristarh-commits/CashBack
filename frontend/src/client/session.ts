/**
 * Сеанс клиента.
 *
 * Токен выпускает банк: его приложение открывает страницу по ссылке
 * `/client/#token=…`. Часть адреса после `#` браузер не отправляет серверу,
 * поэтому токен не попадает в журналы. Страница сразу убирает его из адресной
 * строки и держит в sessionStorage — до закрытия вкладки.
 *
 * Подпись здесь не проверяется, это делает mobile_api: из токена нужен только
 * id клиента для адресов API.
 */
const STORAGE_KEY = "cashback.client.session";

export interface Session {
  token: string;
  userId: string;
  /** Номер клиента, если вошли через демонстрационный вход. */
  demoCustomer?: string;
}

function subject(token: string): string | null {
  try {
    const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const { sub } = JSON.parse(atob(payload)) as { sub?: unknown };
    return typeof sub === "string" && sub ? sub : null;
  } catch {
    return null;
  }
}

export function startSession(token: string, demoCustomer?: string): Session | null {
  const userId = subject(token);
  if (!userId) return null;
  const session: Session = { token, userId, ...(demoCustomer && { demoCustomer }) };
  try {
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } catch { /* хранилище запрещено: сеанс — до перезагрузки страницы */ }
  return session;
}

export function endSession(): void {
  try {
    sessionStorage.removeItem(STORAGE_KEY);
  } catch { /* см. выше */ }
}

/** Сеанс из ссылки банка, а без неё — начатый в этой вкладке раньше. */
export function restoreSession(): Session | null {
  const token = new URLSearchParams(window.location.hash.slice(1)).get("token");
  if (token !== null) {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    endSession(); // ссылка другого клиента не должна открыть прежнего
    return startSession(token);
  }
  try {
    const stored = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? "null") as Session | null;
    return stored?.token && stored.userId ? stored : null;
  } catch {
    return null;
  }
}
