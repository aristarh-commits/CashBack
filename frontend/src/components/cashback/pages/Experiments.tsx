// A/B-эксперименты (фаза 16): список из GET /experiments, серверный
// two-proportion z-test из /experiments/{id}/results, start/stop по FSM.
// В демо-режиме — статичные mock-данные, чтобы страница жила без бэкенда.
import { useState } from "react";
import { Card, Button, Input, Modal, Select, Toast, LiveStatus } from "../UI";
import { Icon } from "../Icon";
import {
  useExperiments, useExperimentResults, useExperimentOps, panelState,
} from "@/shared/api/live";
import type {
  ABExperiment, ABExperimentCreatePayload, ABResults, ABStatus, ABVariant, ABVariantStats,
} from "@/shared/api/types";
import type { CurrentUser, ToastMessage } from "@/shared/model";

// ── Демо-данные (backend офлайн) ──────────────────────────────────────────────
const MOCK_EXPERIMENTS: ABExperiment[] = [
  {
    experiment_id: "mock-1",
    name: "LightGBM vs SVD-baseline (ranking)",
    status: "ACTIVE",
    target_metric: "acceptance_rate",
    start_date: "2026-06-20T00:00:00Z",
    end_date: null,
    variants: [
      { variant_id: "m1a", name: "control", traffic_weight: 0.5, strategy_class: "SVDRanker", is_control: true },
      { variant_id: "m1b", name: "treatment", traffic_weight: 0.5, strategy_class: "LightGBMRanker" },
    ],
  },
  {
    experiment_id: "mock-2",
    name: "Три предложения вместо пяти",
    status: "DRAFT",
    target_metric: "acceptance_rate",
    start_date: "2026-07-09T00:00:00Z",
    end_date: null,
    variants: [
      { variant_id: "m2a", name: "five", traffic_weight: 0.5, strategy_class: "LightGBMRanker", strategy_params: { top_k: 5 }, is_control: true },
      { variant_id: "m2b", name: "three", traffic_weight: 0.5, strategy_class: "LightGBMRanker", strategy_params: { top_k: 3 } },
    ],
  },
];

const MOCK_RESULTS: Record<string, ABResults> = {
  "mock-1": {
    experiment_id: "mock-1",
    target_metric: "acceptance_rate",
    control:   { variant_id: "m1a", name: "control",   n: 1000, successes: 82,  rate: 0.082, cashback: "11840.00", purchases: 61 },
    treatment: { variant_id: "m1b", name: "treatment", n: 1000, successes: 104, rate: 0.104, cashback: "14980.00", purchases: 78 },
    diff: 0.022, z: 2.31, p_value: 0.0209,
    confidence_interval: [0.0033, 0.0407],
    significance: "significant",
    winner: "treatment",
  },
};

const STATUS_STYLE = {
  ACTIVE:  { label: "Идёт",      bg: "oklch(0.93 0.06 160)", color: "oklch(0.35 0.15 160)" },
  DRAFT:   { label: "Черновик",  bg: "#f1f5f9",              color: "#64748b" },
  STOPPED: { label: "Остановлен", bg: "#fef3c7",             color: "#92400e" },
};

const SIGNIFICANCE_STYLE = {
  significant: { label: "Статистически значимо", bg: "oklch(0.93 0.06 160)", color: "oklch(0.30 0.15 160)", icon: "circle-check" },
  trending:    { label: "Тренд (p < 0.20)",       bg: "#fef3c7",              color: "#92400e",              icon: "trending-up" },
  no_data:     { label: "Недостаточно данных",    bg: "#f1f5f9",              color: "#64748b",              icon: "" },
};
// Значимо, но тест хуже контроля (B34): не зелёная «галочка», а предупреждение.
const SIGNIFICANT_WORSE = { label: "Статистически значимо", bg: "#fee2e2", color: "#991b1b", icon: "triangle-alert" };

/** Кто значимо лучше: поле API ``winner`` (B34), для старого ответа — знак diff. */
function abWinner(results: ABResults | null): ABResults["winner"] {
  if (!results || results.significance !== "significant") return null;
  if (results.winner !== undefined) return results.winner;
  return results.diff > 0 ? "treatment" : results.diff < 0 ? "control" : null;
}

// Что вариант меняет в выдаче: тот же список принимает API (schemas.ABStrategy).
const STRATEGIES = [
  { value: "LightGBMRanker",     label: "По модели, как обычно" },
  { value: "SVDRanker",          label: "По отбору SVD, без модели" },
  { value: "PopularityRanker",   label: "Популярные категории первыми" },
  { value: "CashbackRateRanker", label: "Высокая ставка первой" },
];
const strategyLabel = (v: ABVariant) =>
  STRATEGIES.find(s => s.value === v.strategy_class)?.label ?? v.strategy_class;
const offersLabel = (v: ABVariant) =>
  v.strategy_params?.top_k ? `предложений: ${v.strategy_params.top_k}` : "предложений: как обычно";

// Метрика одна; у экспериментов прежних версий могла быть любая.
const metricLabel = (m: string) => (m === "acceptance_rate" ? "доля принявших" : m);

/** Контроль эксперимента: явная роль, для старых данных — первый вариант. */
const isControlVariant = (exp: ABExperiment, v: ABVariant, i: number) =>
  exp.variants.some(x => x.is_control) ? !!v.is_control : i === 0;

const money = (value: number) =>
  `${value.toLocaleString("ru", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;

/** Во сколько обошёлся вариант: всего и на клиента — группы бывают разного размера. */
function VariantCost({ stats }: { stats: ABVariantStats }) {
  const rows = stats.cashback === null ? null : [
    { l: "Начислено кэшбэка", v: Number(stats.cashback) },
    { l: "на клиента", v: stats.n ? Number(stats.cashback) / stats.n : null },
    { l: "на принявшего", v: stats.successes ? Number(stats.cashback) / stats.successes : null },
  ];
  return (
    <div data-testid="ab-cost" style={{ marginTop: 12, paddingTop: 10, borderTop: "1px solid #eef2f7", fontSize: 12, color: "#5a6a7e" }}>
      {rows === null ? "Расход неизвестен: показы записаны без предложений" : rows.map(r => (
        <div key={r.l} style={{ display: "flex", justifyContent: "space-between", gap: 8, marginTop: 3 }}>
          <span>{r.l}</span>
          <strong style={{ color: "#0d1929", whiteSpace: "nowrap" }}>{r.v === null ? "—" : money(r.v)}</strong>
        </div>
      ))}
      {rows !== null && <div style={{ fontSize: 11, color: "#8896a8", marginTop: 4 }}>покупок с кэшбэком: {stats.purchases.toLocaleString("ru")}</div>}
    </div>
  );
}

function StatusPill({ status }: { status: ABStatus }) {
  const s = STATUS_STYLE[status] ?? STATUS_STYLE.DRAFT;
  return (
    <span style={{
      display: "inline-flex", padding: "3px 10px", borderRadius: 20,
      fontSize: 11, fontWeight: 700, background: s.bg, color: s.color,
    }}>{s.label}</span>
  );
}

// ── Страница ──────────────────────────────────────────────────────────────────
function Experiments({ currentUser, isLive }: { currentUser: CurrentUser; isLive: boolean }) {
  const isAdmin = currentUser.role === "admin";
  const listQ = useExperiments(isLive);
  const ops = useExperimentOps();
  // null — ничего не выбрано: показываем первый эксперимент списка.
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [toast, setToast] = useState<ToastMessage | null>(null);

  const experiments = isLive ? (listQ.data ?? []) : MOCK_EXPERIMENTS;
  const selected = experiments.find(e => e.experiment_id === selectedId) ?? experiments[0] ?? null;

  const resultsQ = useExperimentResults(
    selected && isLive ? selected.experiment_id : null, isLive,
  );
  const results = isLive
    ? (resultsQ.data ?? null)
    : (selected ? MOCK_RESULTS[selected.experiment_id] ?? null : null);
  // B10: ошибка результатов ≠ «событий ещё нет».
  const resultsState = isLive ? panelState(resultsQ, () => false) : "ready";
  const winner = abWinner(results);

  async function handleStatus(action: "start" | "stop") {
    if (!selected) return;
    if (!isLive) {
      setToast({ msg: "В демо-режиме статусы не меняются", type: "info" });
      return;
    }
    try {
      await ops.setStatus.mutateAsync({ id: selected.experiment_id, action });
      setToast({
        msg: action === "start" ? "Эксперимент запущен" : "Эксперимент остановлен",
        type: "success",
      });
    } catch { /* тост — от интерцептора */ }
  }

  async function handleCreate(payload: ABExperimentCreatePayload) {
    if (!isLive) {
      setToast({ msg: "Создание доступно в live-режиме", type: "info" });
      return;
    }
    try {
      const created = await ops.create.mutateAsync(payload);
      setSelectedId(created.experiment_id);
      setShowCreate(false);
      setToast({ msg: "Эксперимент создан (статус DRAFT)", type: "success" });
    } catch { /* тост — от интерцептора */ }
  }

  const fmtDate = (iso: string | null) => iso ? new Date(iso).toLocaleDateString("ru") : "—";

  return (
    <div style={{ display: "flex", gap: 20, maxWidth: 1400 }}>
      {/* Left: list */}
      <div style={{ width: 340, flexShrink: 0, display: "flex", flexDirection: "column", gap: 10 }}>
        {isAdmin && (
          <Button variant="primary" style={{ justifyContent: "center" }} onClick={() => setShowCreate(true)}>
            <span style={{ fontSize: 16 }}>+</span> Новый эксперимент
          </Button>
        )}
        {isLive && listQ.isError && (
          <LiveStatus state="error" onRetry={() => listQ.refetch()}
                      errorText="Список экспериментов не загрузился: сервер ответил ошибкой." />
        )}
        {experiments.length === 0 && !(isLive && (listQ.isError || listQ.isLoading)) && (
          <Card style={{ padding: 24, textAlign: "center", color: "#94a3b8", fontSize: 13 }}>
            Экспериментов пока нет
          </Card>
        )}
        {experiments.map(e => {
          const sel = selected?.experiment_id === e.experiment_id;
          return (
            <div key={e.experiment_id} onClick={() => setSelectedId(e.experiment_id)} style={{
              background: "white", borderRadius: 10, padding: "14px 16px", cursor: "pointer",
              border: sel ? "2px solid oklch(0.65 0.18 230)" : "1px solid #e8edf4",
              boxShadow: sel ? "0 0 0 3px oklch(0.85 0.08 230)" : "0 1px 3px rgba(0,0,0,0.04)",
              transition: "all 0.15s",
            }}>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 8 }}>
                <div style={{ fontWeight: 700, fontSize: 13, color: "#0d1929", textWrap: "balance" }}>{e.name}</div>
                <StatusPill status={e.status} />
              </div>
              <div style={{ fontSize: 11, color: "#8896a8", marginTop: 6 }}>
                метрика: <strong style={{ color: "#64748b" }}>{metricLabel(e.target_metric)}</strong>
                {" · "}{e.variants.length} варианта{" · "}с {fmtDate(e.start_date)}
              </div>
            </div>
          );
        })}
      </div>

      {/* Right: detail */}
      <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 20, minWidth: 0 }}>
        {!selected ? (
          <Card style={{ padding: 48, textAlign: "center", color: "#94a3b8" }}>Выберите эксперимент</Card>
        ) : (
          <>
            {/* Header + actions */}
            <Card style={{ padding: "20px 24px" }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
                <div>
                  <div style={{ fontSize: 17, fontWeight: 700, color: "#0d1929" }}>{selected.name}</div>
                  <div style={{ fontSize: 12, color: "#8896a8", marginTop: 4 }}>
                    Целевая метрика: <strong>{metricLabel(selected.target_metric)}</strong> · старт {fmtDate(selected.start_date)}
                    {isLive && <> · <strong style={{ color: "oklch(0.45 0.15 160)" }}>live API</strong></>}
                  </div>
                </div>
                {isAdmin && (
                  <div style={{ display: "flex", gap: 8 }}>
                    {selected.status === "DRAFT" && (
                      <Button variant="success" onClick={() => handleStatus("start")}>▶ Запустить</Button>
                    )}
                    {selected.status === "ACTIVE" && (
                      <Button variant="danger" onClick={() => handleStatus("stop")}>⏹ Остановить</Button>
                    )}
                  </div>
                )}
              </div>
            </Card>

            {/* Variants */}
            <Card style={{ padding: 24 }}>
              <div style={{ fontSize: 14, fontWeight: 700, color: "#0d1929", marginBottom: 14 }}>Варианты и трафик</div>
              <div style={{ display: "grid", gridTemplateColumns: `repeat(${Math.min(selected.variants.length, 4)}, 1fr)`, gap: 12 }}>
                {selected.variants.map((v, i) => (
                  <div key={v.variant_id} style={{
                    borderRadius: 10, padding: "14px 16px",
                    border: "1px solid #e8edf4",
                    background: isControlVariant(selected, v, i) ? "#f8fafc" : "oklch(0.97 0.03 230)",
                  }}>
                    <div style={{ display: "flex", justifyContent: "space-between", gap: 8 }}>
                      <span style={{ fontSize: 13, fontWeight: 700, color: "#0d1929" }}>{v.name}</span>
                      {isControlVariant(selected, v, i) && (
                        <span data-testid="ab-control" style={{ fontSize: 11, color: "#94a3b8" }}>контроль</span>
                      )}
                    </div>
                    <div style={{ fontSize: 11, color: "#8896a8", marginTop: 4 }}>{strategyLabel(v)}</div>
                    <div style={{ fontSize: 11, color: "#8896a8", marginTop: 2 }}>{offersLabel(v)}</div>
                    <div style={{ marginTop: 10, fontSize: 22, fontWeight: 700, fontFamily: "'JetBrains Mono', monospace", color: "oklch(0.45 0.18 230)" }}>
                      {Math.round(v.traffic_weight * 100)}%
                    </div>
                    <div style={{ fontSize: 10, color: "#94a3b8" }}>доля трафика</div>
                  </div>
                ))}
              </div>
            </Card>

            {/* Results */}
            <Card style={{ padding: 24 }}>
              <div style={{ fontSize: 14, fontWeight: 700, color: "#0d1929", marginBottom: 4 }}>
                Результаты — two-proportion z-test
              </div>
              <div style={{ fontSize: 12, color: "#8896a8", marginBottom: 18 }}>
                Доля клиентов, принявших хотя бы одно предложение, среди тех, кому их показали
              </div>

              {resultsState === "error" || resultsState === "loading" ? (
                <LiveStatus state={resultsState} onRetry={() => resultsQ.refetch()}
                            errorText="Результаты не загрузились: сервер ответил ошибкой." />
              ) : !results ? (
                <div style={{ padding: "22px 16px", background: "#f8fafc", borderRadius: 10, fontSize: 13, color: "#64748b", textAlign: "center" }}>
                  Результатов пока нет — эксперимент не собрал события
                </div>
              ) : (
                <>
                  {/* Variant stats */}
                  <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 18 }}>
                    {[results.control, results.treatment].map((v, i) => (
                      <div key={v.variant_id} style={{
                        borderRadius: 10, padding: "16px 18px",
                        border: winner === (i === 0 ? "control" : "treatment")
                          ? "2px solid oklch(0.65 0.18 160)" : "1px solid #e8edf4",
                      }}>
                        <div style={{ display: "flex", justifyContent: "space-between" }}>
                          <span style={{ fontSize: 13, fontWeight: 700, color: "#0d1929" }}>{v.name}</span>
                          <span style={{ fontSize: 11, color: "#94a3b8" }}>{i === 0 ? "контроль" : "тест"}</span>
                        </div>
                        <div style={{ marginTop: 10, fontSize: 26, fontWeight: 700, fontFamily: "'JetBrains Mono', monospace", color: winner === (i === 0 ? "control" : "treatment") ? "oklch(0.45 0.18 160)" : "#374151" }}>
                          {(v.rate * 100).toFixed(2)}%
                        </div>
                        <div style={{ fontSize: 11, color: "#8896a8", marginTop: 2 }}>
                          приняли {v.successes.toLocaleString("ru")} из {v.n.toLocaleString("ru")} клиентов
                        </div>
                        <VariantCost stats={v} />
                      </div>
                    ))}
                  </div>

                  {/* Stats row */}
                  <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 12, marginBottom: 16 }}>
                    {[
                      { l: "Δ конверсии", v: `${results.diff >= 0 ? "+" : ""}${(results.diff * 100).toFixed(2)} п.п.` },
                      { l: "z-статистика", v: results.z != null ? results.z.toFixed(2) : "—" },
                      { l: "p-value", v: results.p_value != null ? results.p_value.toFixed(4) : "—" },
                      { l: "95% CI, п.п.", v: results.confidence_interval
                          ? `[${(results.confidence_interval[0] * 100).toFixed(2)}; ${(results.confidence_interval[1] * 100).toFixed(2)}]`
                          : "—" },
                    ].map(m => (
                      <div key={m.l} style={{ background: "#f8fafc", borderRadius: 10, padding: "12px 14px" }}>
                        <div style={{ fontSize: 10, fontWeight: 700, color: "#8896a8", textTransform: "uppercase", letterSpacing: "0.5px" }}>{m.l}</div>
                        <div style={{ fontSize: 17, fontWeight: 700, fontFamily: "'JetBrains Mono', monospace", color: "#0d1929", marginTop: 4 }}>{m.v}</div>
                      </div>
                    ))}
                  </div>

                  <div style={{ fontSize: 12, color: "#8896a8", marginBottom: 12 }}>
                    Значимость считается только для доли принявших. Кэшбэк — по предложениям, которые показал вариант,
                    за вычетом возвратов; пока предложения действуют, он ещё растёт.
                  </div>

                  {/* Verdict */}
                  {(() => {
                    // B34: «значимо» — не «тест лучше»: направление даёт winner.
                    const s = winner === "control"
                      ? SIGNIFICANT_WORSE
                      : SIGNIFICANCE_STYLE[results.significance] ?? SIGNIFICANCE_STYLE.no_data;
                    return (
                      <div data-testid="ab-verdict" style={{ background: s.bg, color: s.color, borderRadius: 10, padding: "12px 16px", fontSize: 13, fontWeight: 600, display: "flex", gap: 8, alignItems: "center" }}>
                        {s.icon && <Icon name={s.icon} size={15} color={s.color} />}
                        {s.label}
                        {winner === "treatment" && (
                          <span style={{ fontWeight: 400 }}>
                            — вариант «{results.treatment.name}» лучше контроля «{results.control.name}», результат можно катить в прод
                          </span>
                        )}
                        {winner === "control" && (
                          <span style={{ fontWeight: 400 }}>
                            — вариант «{results.treatment.name}» хуже контроля «{results.control.name}», катить не стоит
                          </span>
                        )}
                      </div>
                    );
                  })()}
                </>
              )}
            </Card>
          </>
        )}
      </div>

      {showCreate && (
        <CreateExperimentModal
          onSave={handleCreate}
          onClose={() => setShowCreate(false)}
        />
      )}

      {toast && <Toast message={toast.msg} type={toast.type} onClose={() => setToast(null)} />}
    </div>
  );
}

// ── Создание эксперимента (A/B, 50/50) ────────────────────────────────────────
function CreateExperimentModal({ onSave, onClose }: {
  onSave: (payload: ABExperimentCreatePayload) => void; onClose: () => void;
}) {
  const [form, setForm] = useState({
    name: "",
    control: "control",
    treatment: "treatment",
    controlStrategy: "LightGBMRanker",
    treatmentStrategy: "CashbackRateRanker",
    controlTopK: "",
    treatmentTopK: "",
  });
  const set = (k: keyof typeof form, v: string) => setForm(f => ({ ...f, [k]: v }));
  const sameNames = form.control.trim() !== "" && form.control.trim() === form.treatment.trim();
  // Одинаковые варианты сравнивать не с чем.
  const sameVariants = form.controlStrategy === form.treatmentStrategy
    && form.controlTopK === form.treatmentTopK;
  const topKValid = [form.controlTopK, form.treatmentTopK]
    .every(k => k === "" || (/^\d+$/.test(k) && +k >= 1 && +k <= 20));
  const valid = form.name && form.control && form.treatment && !sameNames && !sameVariants && topKValid;
  const params = (topK: string) => (topK === "" ? null : { top_k: +topK });

  function submit() {
    if (!valid) return;
    onSave({
      name: form.name,
      target_metric: "acceptance_rate",
      start_date: new Date().toISOString(),
      end_date: null,
      variants: [
        { name: form.control, traffic_weight: 0.5, strategy_class: form.controlStrategy, strategy_params: params(form.controlTopK), is_control: true },
        { name: form.treatment, traffic_weight: 0.5, strategy_class: form.treatmentStrategy, strategy_params: params(form.treatmentTopK) },
      ],
    });
  }

  return (
    <Modal open title="Новый A/B-эксперимент" onClose={onClose} width={520}>
      <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
        <Input label="Название" value={form.name} onChange={v => set("name", v)}
               placeholder="Например: высокая ставка первой" required />
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
          <Input label="Вариант A (контроль)" value={form.control} onChange={v => set("control", v)} required />
          <Input label="Вариант B (тест)" value={form.treatment} onChange={v => set("treatment", v)} required />
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "minmax(0, 1fr) minmax(0, 1fr)", gap: 12 }}>
          <Select label="Порядок предложений A" value={form.controlStrategy}
                  onChange={v => set("controlStrategy", v)} options={STRATEGIES} />
          <Select label="Порядок предложений B" value={form.treatmentStrategy}
                  onChange={v => set("treatmentStrategy", v)} options={STRATEGIES} />
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
          <Input label="Сколько предложений A" value={form.controlTopK}
                 onChange={v => set("controlTopK", v)} placeholder="как обычно" />
          <Input label="Сколько предложений B" value={form.treatmentTopK}
                 onChange={v => set("treatmentTopK", v)} placeholder="как обычно" />
        </div>
        {sameNames && (
          <div style={{ fontSize: 12, color: "#991b1b" }}>Названия вариантов должны различаться</div>
        )}
        {sameVariants && (
          <div style={{ fontSize: 12, color: "#991b1b" }}>Варианты одинаковые: измените порядок или число предложений</div>
        )}
        {!topKValid && (
          <div style={{ fontSize: 12, color: "#991b1b" }}>Число предложений — от 1 до 20</div>
        )}
        <div style={{ fontSize: 12, color: "#8896a8", background: "#f8fafc", borderRadius: 8, padding: "10px 12px" }}>
          Клиенты делятся 50/50, ставка кэшбэка у всех прежняя. Эксперимент создаётся
          черновиком: запустите его из панели. Одновременно идёт только один.
        </div>
        <div style={{ display: "flex", gap: 10 }}>
          <Button variant="primary" style={{ flex: 1 }} disabled={!valid} onClick={submit}>Создать</Button>
          <Button variant="secondary" onClick={onClose}>Отмена</Button>
        </div>
      </div>
    </Modal>
  );
}

export default Experiments;
