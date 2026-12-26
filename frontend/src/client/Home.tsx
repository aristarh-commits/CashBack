import { useCallback, useEffect, useState } from "react";
import { History as HistoryIcon, LayoutGrid, Percent, type LucideIcon } from "lucide-react";
import { Categories } from "./Categories";
import { History } from "./History";
import { Offers } from "./Offers";
import type { Session } from "./session";

export interface TabProps {
  session: Session;
  /** Короткое сообщение внизу экрана: чем закончилось действие. */
  notify: (text: string, bad?: boolean) => void;
}

const TABS: { key: string; label: string; icon: LucideIcon; Page: (p: TabProps) => React.ReactNode }[] = [
  { key: "offers", label: "Предложения", icon: Percent, Page: Offers },
  { key: "history", label: "История", icon: HistoryIcon, Page: History },
  { key: "categories", label: "Категории", icon: LayoutGrid, Page: Categories },
];
const NOTICE_MS = 5000;

const tabFromAddress = () =>
  TABS.find(t => t.key === window.location.hash.slice(1)) ?? TABS[0];

export function Home({ session, onSignOut }: { session: Session; onSignOut: () => void }) {
  const [notice, setNotice] = useState<{ text: string; bad: boolean } | null>(null);
  // Вкладка — в адресе: работает «назад», а обновление страницы её не сбросит.
  const [tab, setTab] = useState(tabFromAddress);
  useEffect(() => {
    const onChange = () => { setTab(tabFromAddress()); setNotice(null); window.scrollTo(0, 0); };
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);

  const notify = useCallback((text: string, bad = false) => setNotice({ text, bad }), []);
  useEffect(() => {
    if (!notice) return;
    const timer = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(timer);
  }, [notice]);

  return (
    <div className="shell">
      <header className="top">
        <h1>Мой кэшбэк</h1>
        {session.demoCustomer && (
          <button type="button" className="plain" onClick={onSignOut}
                  title={`Сейчас: ${session.demoCustomer}`}>
            Сменить клиента
          </button>
        )}
      </header>
      <nav className="tabs" aria-label="Разделы">
        {TABS.map(({ key, label, icon: Icon }) => (
          <a key={key} href={`#${key}`} aria-current={tab.key === key ? "page" : undefined}>
            <Icon size={21} strokeWidth={1.8} aria-hidden />
            {label}
          </a>
        ))}
      </nav>
      <main><tab.Page session={session} notify={notify} /></main>
      <div className="toast-area" role="status" aria-live="polite">
        {notice && <p className={notice.bad ? "toast bad" : "toast"}>{notice.text}</p>}
      </div>
    </div>
  );
}
