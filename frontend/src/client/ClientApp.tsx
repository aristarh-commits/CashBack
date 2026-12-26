import { useState } from "react";
import {
  MutationCache, QueryCache, QueryClient, QueryClientProvider,
} from "@tanstack/react-query";
import { ApiError } from "./api";
import { Home } from "./Home";
import { SignIn } from "./SignIn";
import { endSession, restoreSession, startSession, type Session } from "./session";

/** Повтор — только если есть надежда: сеть или сбой сервера, один раз. */
const worthRetrying = (failures: number, error: Error) =>
  failures < 1 && !(error instanceof ApiError && error.status >= 400 && error.status < 500);

export function ClientApp() {
  const [session, setSession] = useState<Session | null>(restoreSession);
  const [expired, setExpired] = useState(false);

  const [queryClient] = useState(() => {
    const onError = (error: Error) => {
      if (!(error instanceof ApiError) || error.status !== 401) return;
      endSession();
      setExpired(true);
      setSession(null);
    };
    return new QueryClient({
      queryCache: new QueryCache({ onError }),
      mutationCache: new MutationCache({ onError }),
      defaultOptions: {
        queries: { retry: worthRetrying, refetchOnWindowFocus: false, staleTime: 30_000 },
      },
    });
  });

  const signIn = (token: string, demoCustomer: string) => {
    queryClient.clear();
    setExpired(false);
    setSession(startSession(token, demoCustomer));
  };
  const signOut = () => {
    endSession();
    queryClient.clear();
    setSession(null);
  };

  return (
    <QueryClientProvider client={queryClient}>
      {session
        ? <Home key={session.token} session={session} onSignOut={signOut} />
        : <SignIn expired={expired} onSignIn={signIn} />}
    </QueryClientProvider>
  );
}
