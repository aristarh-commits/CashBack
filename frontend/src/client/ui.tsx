/** Мелочи, общие для вкладок: значок категории, загрузка, пусто, ошибка. */
import type { ReactNode } from "react";
import { ShoppingBag } from "lucide-react";
import ICONS from "./categoryIcons";

export function CategoryMark({ mcc }: { mcc: string }) {
  const Icon = ICONS[mcc] ?? ShoppingBag;
  return <span className="mark" aria-hidden><Icon size={20} strokeWidth={1.8} /></span>;
}

export function Skeleton({ rows }: { rows: number }) {
  return (
    <div role="status" aria-label="Загружаем">
      {Array.from({ length: rows }, (_, i) => <div key={i} className="skeleton" />)}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

export function Failure({ text, onRetry }: { text: string; onRetry: () => void }) {
  return (
    <div className="failure" role="alert">
      <span>{text}</span>
      <button type="button" className="plain" onClick={onRetry}>Повторить</button>
    </div>
  );
}
