/**
 * Страница открыта без токена. В рабочей системе её открывает приложение
 * банка, и здесь остаётся только подсказать это; на стенде, где включён
 * DEMO_LOGIN, можно выбрать придуманного клиента.
 */
import { useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ChevronRight, WalletCards } from "lucide-react";
import { ApiError, demoLogin, getDemoCustomers } from "./api";
import { money } from "./format";
import { Failure, Skeleton } from "./ui";

interface SignInProps {
  expired: boolean;
  onSignIn: (token: string, demoCustomer: string) => void;
}

export function SignIn({ expired, onSignIn }: SignInProps) {
  const [number, setNumber] = useState("");
  const customers = useQuery({ queryKey: ["demo-customers"], queryFn: getDemoCustomers });
  const login = useMutation({
    mutationFn: async (externalId: string) => ({ externalId, token: await demoLogin(externalId) }),
    onSuccess: ({ token, externalId }) => onSignIn(token, externalId),
  });
  const noDemo = customers.error instanceof ApiError && customers.error.status === 404;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (number.trim()) login.mutate(number.trim());
  };

  return (
    <main className="signin">
      <WalletCards className="signin-mark" size={36} strokeWidth={1.6} aria-hidden />
      <h1>Мой кэшбэк</h1>
      {expired && <p className="notice" role="status">Сеанс закончился. Войдите ещё раз.</p>}

      {noDemo && <p className="lead">Откройте раздел «Кэшбэк» в приложении банка: оно узнает вас само.</p>}
      {customers.isPending && <Skeleton rows={3} />}
      {customers.isError && !noDemo && (
        <Failure text="Не удалось связаться с сервисом." onRetry={() => customers.refetch()} />
      )}
      {customers.data && (
        <>
          <p className="lead">
            Это стенд с придуманными клиентами. Выберите, чьими глазами посмотреть.
          </p>
          <ul className="customers">
            {customers.data.map(c => (
              <li key={c.external_id}>
                <button type="button" disabled={login.isPending}
                        onClick={() => login.mutate(c.external_id)}>
                  <span>
                    <b>{c.external_id}</b>
                    <small>
                      ждёт выплаты {money(c.pending_amount)}, выплачено {money(c.paid_amount)}
                    </small>
                  </span>
                  <ChevronRight size={18} aria-hidden />
                </button>
              </li>
            ))}
          </ul>
          <form className="number" onSubmit={submit}>
            <label htmlFor="customer-number">Или введите номер клиента</label>
            <div>
              <input id="customer-number" value={number} placeholder="demo_00000042"
                     autoComplete="off" onChange={e => setNumber(e.target.value)} />
              <button type="submit" className="primary" disabled={login.isPending || !number.trim()}>
                Войти
              </button>
            </div>
          </form>
          {login.isError && (
            <p className="notice bad" role="alert">
              {login.error instanceof ApiError && login.error.status === 404
                ? "Такого клиента на стенде нет. Номера начинаются с demo_."
                : "Не удалось войти. Попробуйте ещё раз."}
            </p>
          )}
        </>
      )}
    </main>
  );
}
