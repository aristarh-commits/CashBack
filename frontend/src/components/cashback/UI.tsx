// Shared UI primitives (ported from Cashback2.zip → UI.jsx).
import React from "react";
import type { CSSProperties, ReactNode } from "react";
import type { ToastMessage } from "@/shared/model";
import type { PanelState } from "@/shared/api/live";
import { Icon } from "./Icon";
import { STATUS_CONFIG, formatTrend } from "./uiFormat";

// ── Status Badge ──────────────────────────────────────────────────────────────
export function StatusBadge({ status }: { status: keyof typeof STATUS_CONFIG }) {
  const cfg = STATUS_CONFIG[status];
  return (
    <span style={{
      display: "inline-flex", alignItems: "center", gap: 5,
      padding: "3px 10px", borderRadius: 20, fontSize: 12, fontWeight: 600,
      background: cfg.bg, color: cfg.color,
    }}>
      <span style={{ width: 6, height: 6, borderRadius: "50%", background: cfg.dot, flexShrink: 0 }}></span>
      {cfg.label}
    </span>
  );
}

// ── Card ──────────────────────────────────────────────────────────────────────
interface CardProps {
  children: ReactNode;
  style?: CSSProperties;
  onClick?: () => void;
  hover?: boolean;
}

export function Card({ children, style = {}, onClick, hover = false }: CardProps) {
  const [hovered, setHovered] = React.useState(false);
  return (
    <div
      onClick={onClick}
      onMouseEnter={() => hover && setHovered(true)}
      onMouseLeave={() => hover && setHovered(false)}
      style={{
        background: "white",
        borderRadius: 12,
        border: "1px solid #e8edf4",
        boxShadow: hovered ? "0 4px 20px rgba(0,0,0,0.08)" : "0 1px 3px rgba(0,0,0,0.04)",
        transition: "box-shadow 0.2s, transform 0.2s",
        transform: hovered ? "translateY(-1px)" : "none",
        cursor: onClick ? "pointer" : "default",
        ...style,
      }}
    >
      {children}
    </div>
  );
}

// ── Stat Card ─────────────────────────────────────────────────────────────────
// trend: число — дельта в %; null — сравнивать не с чем («—»); undefined —
// строки тренда нет вовсе.
interface StatCardProps {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  trend?: number | null;
  trendCaption?: string;
  color?: string;
  icon?: string;
}

export function StatCard({ label, value, sub, trend, trendCaption = "vs пред. период",
                           color = "oklch(0.65 0.18 230)", icon }: StatCardProps) {
  const known = trend != null && Number.isFinite(trend);
  const up = known && trend > 0;
  return (
    <Card style={{ padding: "20px 24px" }}>
      <div style={{ display: "flex", alignItems: "flex-start", justifyContent: "space-between" }}>
        <div>
          <div style={{ fontSize: 12, color: "#8896a8", fontWeight: 600, textTransform: "uppercase", letterSpacing: "0.5px", marginBottom: 8 }}>{label}</div>
          <div style={{ fontSize: 28, fontWeight: 700, color: "#0d1929", fontFamily: "'JetBrains Mono', monospace", letterSpacing: "-1px" }}>{value}</div>
          {sub && <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4 }}>{sub}</div>}
        </div>
        {icon && (
          <div style={{
            width: 40, height: 40, borderRadius: 10,
            background: color + "20",
            display: "flex", alignItems: "center", justifyContent: "center",
          }}>
            <Icon name={icon} size={20} color={color} />
          </div>
        )}
      </div>
      {trend !== undefined && (
        <div style={{ marginTop: 12, display: "flex", alignItems: "center", gap: 4 }}
             data-testid="stat-trend"
             title={known ? undefined : "Мало данных для сравнения периодов"}>
          <span style={{ color: !known ? "#8896a8" : up ? "#16a34a" : "#dc2626",
                         fontSize: 12, fontWeight: 600 }}>
            {known ? (up ? "▲ " : trend < 0 ? "▼ " : "") : ""}{formatTrend(trend)}
          </span>
          <span style={{ fontSize: 12, color: "#8896a8" }}>{trendCaption}</span>
        </div>
      )}
    </Card>
  );
}

// ── Live-статус панели (B10 / B50) ────────────────────────────────────────────
// Ошибка бэкенда — явная ошибка с повтором, «пусто» — «нет данных»; в
// live-режиме панель никогда не подменяет их демо-цифрами.
interface LiveStatusProps {
  state: PanelState;
  onRetry?: () => void;
  emptyText?: string;
  errorText?: string;
  style?: CSSProperties;
}

export function LiveStatus({ state, onRetry, emptyText = "Нет данных за выбранный период",
                             errorText = "Не удалось загрузить данные с сервера", style = {} }: LiveStatusProps) {
  if (state === "ready") return null;
  const base = { borderRadius: 10, padding: "14px 16px", fontSize: 13,
                 display: "flex", alignItems: "center", gap: 10, ...style };
  if (state === "loading") {
    return (
      <div data-testid="live-loading" style={{ ...base, color: "#94a3b8", background: "#f8fafc" }}>
        Загрузка…
      </div>
    );
  }
  if (state === "error") {
    return (
      <div data-testid="live-error" role="alert"
           style={{ ...base, color: "#991b1b", background: "#fef2f2", border: "1px solid #fecaca" }}>
        <Icon name="triangle-alert" size={16} color="#991b1b" />
        <span style={{ flex: 1 }}>{errorText}</span>
        {onRetry && (
          <button onClick={onRetry} style={{
            border: "1px solid #fca5a5", background: "white", color: "#991b1b", borderRadius: 6,
            padding: "4px 12px", fontSize: 12, fontWeight: 600, cursor: "pointer",
          }}>Повторить</button>
        )}
      </div>
    );
  }
  return (
    <div data-testid="live-empty"
         style={{ ...base, color: "#64748b", background: "#f8fafc", border: "1px dashed #e2e8f0" }}>
      <Icon name="inbox" size={16} color="#94a3b8" />
      {emptyText}
    </div>
  );
}

// ── Progress Bar ──────────────────────────────────────────────────────────────
export function ProgressBar({ value, max, color = "oklch(0.65 0.18 230)", height = 6 }: {
  value: number; max: number; color?: string; height?: number;
}) {
  const pct = max > 0 ? Math.min(100, Math.round((value / max) * 100)) : 0;
  return (
    <div style={{ background: "#f1f5f9", borderRadius: 99, height, overflow: "hidden" }}>
      <div style={{
        height: "100%", borderRadius: 99,
        background: color,
        width: `${pct}%`, transition: "width 0.4s ease",
      }} />
    </div>
  );
}

// ── Table ─────────────────────────────────────────────────────────────────────
export interface TableColumn<Row> {
  key: keyof Row & string;
  label: string;
  align?: CSSProperties["textAlign"];
  // Значение — ячейка row[key]; тип зависит от колонки.
  render?: (value: Row[keyof Row], row: Row) => ReactNode;
}

export function Table<Row extends object>({ columns, rows, onRowClick }: {
  columns: TableColumn<Row>[]; rows: Row[]; onRowClick?: (row: Row) => void;
}) {
  return (
    <div style={{ overflowX: "auto" }}>
      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
        <thead>
          <tr style={{ borderBottom: "2px solid #f1f5f9" }}>
            {columns.map(col => (
              <th key={col.key} style={{
                textAlign: col.align || "left",
                padding: "10px 16px",
                fontSize: 11, fontWeight: 700,
                color: "#8896a8", textTransform: "uppercase", letterSpacing: "0.5px",
                whiteSpace: "nowrap",
              }}>{col.label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row, i) => (
            <tr key={i}
              onClick={() => onRowClick && onRowClick(row)}
              style={{
                borderBottom: "1px solid #f8fafc",
                cursor: onRowClick ? "pointer" : "default",
                transition: "background 0.1s",
              }}
              onMouseEnter={e => { if (onRowClick) e.currentTarget.style.background = "#f8fafc"; }}
              onMouseLeave={e => { e.currentTarget.style.background = ""; }}
            >
              {columns.map(col => (
                <td key={col.key} style={{ padding: "12px 16px", textAlign: col.align || "left", color: "#374151" }}>
                  {col.render ? col.render(row[col.key], row) : row[col.key] as ReactNode}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── Button ─────────────────────────────────────────────────────────────────────
interface ButtonProps {
  children: ReactNode;
  variant?: "primary" | "secondary" | "danger" | "ghost" | "success";
  onClick?: () => void;
  disabled?: boolean;
  size?: "sm" | "md" | "lg";
  style?: CSSProperties;
  title?: string;
}

export function Button({ children, variant = "primary", onClick, disabled, size = "md", style: extStyle = {}, title }: ButtonProps) {
  const [hov, setHov] = React.useState(false);
  const base = {
    primary:   { bg: "oklch(0.55 0.18 230)", hbg: "oklch(0.50 0.18 230)", color: "white", border: "none" },
    secondary: { bg: "white", hbg: "#f8fafc", color: "#374151", border: "1px solid #e2e8f0" },
    danger:    { bg: "#fee2e2", hbg: "#fecaca", color: "#dc2626", border: "1px solid #fca5a5" },
    ghost:     { bg: "transparent", hbg: "#f1f5f9", color: "#64748b", border: "none" },
    success:   { bg: "oklch(0.55 0.18 160)", hbg: "oklch(0.50 0.18 160)", color: "white", border: "none" },
  }[variant];
  const sizes = { sm: { padding: "5px 12px", fontSize: 12 }, md: { padding: "8px 16px", fontSize: 13 }, lg: { padding: "11px 22px", fontSize: 14 } }[size];
  return (
    <button
      onClick={onClick} disabled={disabled} title={title}
      onMouseEnter={() => setHov(true)}
      onMouseLeave={() => setHov(false)}
      style={{
        background: hov ? base.hbg : base.bg, color: base.color, border: base.border,
        borderRadius: 8, fontWeight: 600, cursor: disabled ? "not-allowed" : "pointer",
        opacity: disabled ? 0.5 : 1, transition: "all 0.15s",
        display: "inline-flex", alignItems: "center", gap: 6,
        fontFamily: "inherit", ...sizes, ...extStyle,
      }}
    >{children}</button>
  );
}

// ── Input ─────────────────────────────────────────────────────────────────────
interface InputProps {
  label?: string;
  value: string | number;
  onChange: (value: string) => void;
  placeholder?: string;
  type?: string;
  required?: boolean;
  suffix?: string;
  prefix?: string;
  disabled?: boolean;
  hint?: ReactNode;
}

export function Input({ label, value, onChange, placeholder, type = "text", required, suffix, prefix, disabled = false, hint }: InputProps) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      {label && <label style={{ fontSize: 12, fontWeight: 600, color: "#374151" }}>{label}{required && <span style={{ color: "#ef4444" }}> *</span>}</label>}
      <div style={{ position: "relative", display: "flex", alignItems: "center" }}>
        {prefix && <span style={{ position: "absolute", left: 10, fontSize: 13, color: "#94a3b8", zIndex: 1 }}>{prefix}</span>}
        <input
          type={type} value={value} onChange={e => onChange(e.target.value)} placeholder={placeholder}
          readOnly={disabled} aria-readonly={disabled || undefined}
          style={{
            width: "100%", padding: `9px ${suffix ? 40 : 12}px 9px ${prefix ? 30 : 12}px`,
            border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 13,
            color: disabled ? "#64748b" : "#0d1929", background: disabled ? "#f8fafc" : "white", fontFamily: "inherit",
            outline: "none", transition: "border-color 0.15s", boxSizing: "border-box",
          }}
          onFocus={e => e.target.style.borderColor = "oklch(0.65 0.18 230)"}
          onBlur={e => e.target.style.borderColor = "#e2e8f0"}
        />
        {suffix && <span style={{ position: "absolute", right: 10, fontSize: 13, color: "#94a3b8" }}>{suffix}</span>}
      </div>
      {hint && <div style={{ fontSize: 11, color: "#8896a8" }}>{hint}</div>}
    </div>
  );
}

// ── Select ─────────────────────────────────────────────────────────────────────
interface SelectProps<V extends string> {
  label?: string;
  value: V;
  onChange: (value: V) => void;
  options: Array<{ value: V; label: string }>;
  required?: boolean;
}

export function Select<V extends string>({ label, value, onChange, options, required }: SelectProps<V>) {
  const id = React.useId();
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
      {label && <label htmlFor={id} style={{ fontSize: 12, fontWeight: 600, color: "#374151" }}>{label}{required && <span style={{ color: "#ef4444" }}> *</span>}</label>}
      <select id={id} value={value} onChange={e => onChange(e.target.value as V)} style={{
        padding: "9px 12px", border: "1px solid #e2e8f0", borderRadius: 8, fontSize: 13,
        color: "#0d1929", background: "white", fontFamily: "inherit", outline: "none",
        cursor: "pointer",
      }}>
        {options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>
    </div>
  );
}

// ── SectionHeader ─────────────────────────────────────────────────────────────
export function SectionHeader({ title, action }: { title: string; action?: ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 16 }}>
      <h3 style={{ fontSize: 15, fontWeight: 700, color: "#0d1929", margin: 0 }}>{title}</h3>
      {action}
    </div>
  );
}

// ── Tabs ──────────────────────────────────────────────────────────────────────
export function Tabs<Id extends string>({ tabs, active, onChange }: {
  tabs: Array<{ id: Id; label: string }>; active: Id; onChange: (id: Id) => void;
}) {
  return (
    <div style={{ display: "flex", gap: 0, borderBottom: "2px solid #f1f5f9", marginBottom: 24 }}>
      {tabs.map(tab => (
        <button key={tab.id} onClick={() => onChange(tab.id)} style={{
          padding: "10px 20px", fontSize: 13, fontWeight: active === tab.id ? 700 : 500,
          color: active === tab.id ? "oklch(0.55 0.18 230)" : "#64748b",
          background: "none", border: "none", cursor: "pointer",
          borderBottom: active === tab.id ? "2px solid oklch(0.55 0.18 230)" : "2px solid transparent",
          marginBottom: -2, transition: "all 0.15s",
        }}>{tab.label}</button>
      ))}
    </div>
  );
}

// ── Modal ─────────────────────────────────────────────────────────────────────
export function Modal({ open, onClose, title, children, width = 560 }: {
  open: boolean; onClose: () => void; title: string; children: ReactNode; width?: number;
}) {
  if (!open) return null;
  return (
    <div style={{
      position: "fixed", inset: 0, background: "rgba(0,0,0,0.45)",
      display: "flex", alignItems: "center", justifyContent: "center", zIndex: 1000,
    }} onClick={onClose}>
      <div style={{
        background: "white", borderRadius: 16, width, maxWidth: "90vw", maxHeight: "85vh",
        overflow: "auto", boxShadow: "0 20px 60px rgba(0,0,0,0.2)",
      }} onClick={e => e.stopPropagation()}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", padding: "20px 24px", borderBottom: "1px solid #f1f5f9" }}>
          <h3 style={{ margin: 0, fontSize: 16, fontWeight: 700, color: "#0d1929" }}>{title}</h3>
          <button onClick={onClose} style={{ background: "none", border: "none", cursor: "pointer", fontSize: 20, color: "#94a3b8", padding: "0 4px" }}>×</button>
        </div>
        <div style={{ padding: 24 }}>{children}</div>
      </div>
    </div>
  );
}

// ── Toast ─────────────────────────────────────────────────────────────────────
export function Toast({ message, type = "success", onClose }: {
  message: ToastMessage["msg"]; type?: ToastMessage["type"]; onClose: () => void;
}) {
  // Страницы передают новую onClose на каждый рендер: в зависимостях эффекта
  // она перезапускала бы отсчёт. Новое сообщение отсчёт начинает заново.
  const close = React.useRef(onClose);
  React.useEffect(() => { close.current = onClose; });
  React.useEffect(() => {
    const t = setTimeout(() => close.current(), 3000);
    return () => clearTimeout(t);
  }, [message, type]);
  const colors = { success: { bg: "#f0fdf4", border: "#86efac", color: "#16a34a" }, error: { bg: "#fef2f2", border: "#fca5a5", color: "#dc2626" }, warning: { bg: "#fffbeb", border: "#fcd34d", color: "#b45309" }, info: { bg: "#eff6ff", border: "#93c5fd", color: "#3b82f6" } };
  const c = colors[type];
  return (
    <div style={{
      position: "fixed", bottom: 24, right: 24, zIndex: 9999,
      background: c.bg, border: `1px solid ${c.border}`,
      borderRadius: 10, padding: "12px 20px",
      display: "flex", alignItems: "center", gap: 10,
      boxShadow: "0 4px 16px rgba(0,0,0,0.1)", fontSize: 13, fontWeight: 600, color: c.color,
      animation: "slideIn 0.2s ease",
    }}>
      {type === "success" ? "✓" : type === "error" ? "✗" : type === "warning" ? "⚠" : "ℹ"} {message}
    </div>
  );
}

// ── Разделы страниц «Операции» и «Клиенты» ────────────────────────────────────
export function Pill({ children, tone }: { children: ReactNode; tone: "ok" | "warn" | "bad" | "idle" }) {
  const c = {
    ok:   { bg: "oklch(0.93 0.06 160)", color: "oklch(0.35 0.15 160)" },
    warn: { bg: "#fef3c7", color: "#92400e" },
    bad:  { bg: "#fee2e2", color: "#991b1b" },
    idle: { bg: "#f1f5f9", color: "#64748b" },
  }[tone];
  return (
    <span style={{
      display: "inline-flex", padding: "3px 10px", borderRadius: 20, fontSize: 11, fontWeight: 700,
      background: c.bg, color: c.color, whiteSpace: "nowrap",
    }}>{children}</span>
  );
}

/** Раздел страницы: заголовок, счётчик, пояснение и содержимое. */
export function Section({ title, about, count, children, action, testid }: {
  title: string; about: string; count?: number; children: ReactNode; action?: ReactNode; testid: string;
}) {
  return (
    <div data-testid={testid}>
    <Card style={{ padding: 24 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 12, marginBottom: 14, flexWrap: "wrap" }}>
        <div>
          <div style={{ fontSize: 14, fontWeight: 700, color: "#0d1929" }}>
            {title}{count !== undefined && <span style={{ color: "#8896a8", fontWeight: 600 }}> · {count}</span>}
          </div>
          <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4, maxWidth: 760 }}>{about}</div>
        </div>
        {action}
      </div>
      {children}
    </Card>
    </div>
  );
}
