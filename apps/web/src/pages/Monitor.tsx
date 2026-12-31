import { useState, useEffect, useRef } from "react";
import { budgetReason } from "../components/AmountLimit";
import { money } from "../hooks/evaluation";
import RunPicker from "../components/RunPicker";
import type { RunInfo } from "../hooks/useApi";

interface ProgressEvent {
  run_id: number;
  phase: string;
  message: string;
  round_num: number;
  max_rounds: number;
  tokens_consumed: number;
  candidates_count: number;
  best_score: number | null;
  timestamp: string;
}

const PHASE_LABELS: Record<string, string> = {
  validating: "校验配置",
  baseline: "基线执行",
  baseline_complete: "基线完成",
  evaluating: "评估中",
  failure_analysis: "失败分析",
  reflecting: "反思式优化",
  reflection_complete: "反思完成",
  mutating: "生成候选",
  mutation_complete: "候选生成完成",
  candidate_evaluation: "候选评估",
  evaluation_complete: "评估完成",
  pareto_selection: "Pareto 筛选",
  pareto_complete: "筛选完成",
  regression: "回归验证",
  reporting: "生成报告",
  completed: "完成",
  paused: "已暂停",
  failed: "失败",
};

const PHASE_ORDER = [
  "validating", "baseline", "baseline_complete", "evaluating",
  "failure_analysis", "reflecting", "reflection_complete",
  "mutating", "mutation_complete", "candidate_evaluation",
  "evaluation_complete", "pareto_selection", "pareto_complete",
  "regression", "reporting", "completed",
];

export default function Monitor({requested}:{requested?:number}) {
  return <section className="view active">
    <RunPicker view="monitor" requested={requested}>
      {(id, info) => <LegacyMonitor runId={String(id)} iteration={info?.source_run_id ? info : undefined} />}
    </RunPicker>
  </section>;
}

function LegacyMonitor({runId, iteration}:{runId:string; iteration?:RunInfo}) {
  const [events, setEvents] = useState<ProgressEvent[]>([]);
  const [connected, setConnected] = useState(false);

  const [watching, setWatching] = useState(false);
  const eventSourceRef = useRef<EventSource | null>(null);

  const latestEvent = events[events.length - 1];
  const currentPhase = latestEvent?.phase || "";
  const currentPhaseIdx = PHASE_ORDER.indexOf(currentPhase);

  const startWatch = () => {
    if (!runId || watching) return;

    const es = new EventSource("/api/runs/" + runId + "/stream");
    eventSourceRef.current = es;

    es.addEventListener("connected", () => {
      setConnected(true);
    });

    es.addEventListener("progress", (e) => {
      try {
        const data = JSON.parse(e.data) as ProgressEvent;
        setEvents((prev) => [...prev.slice(-50), data]);
      } catch {}
    });

    es.addEventListener("heartbeat", () => {});

    es.onerror = () => {
      setConnected(false);
    };

    setWatching(true);
    setEvents([]);
  };

  const stopWatch = () => {
    eventSourceRef.current?.close();
    eventSourceRef.current = null;
    setWatching(false);
    setConnected(false);
  };

  useEffect(() => {
    return () => {
      eventSourceRef.current?.close();
    };
  }, []);

  const finished = iteration && ["completed", "failed", "paused"].includes(iteration.phase);
  const progressPct = latestEvent
    ? Math.round((currentPhaseIdx / Math.max(PHASE_ORDER.length - 1, 1)) * 100)
    : 0;

  return (
    <section className="view active">
      <div className="hero">
        <div>
          <div className="eyebrow">Live orchestration</div>
          <h2>Loop 运行监控</h2>
          <p>实时查看优化进度、日志和当前阶段状态。</p>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 16 }}>
        <div className="head">
          <h3>{iteration ? "自动迭代" : "连接监控"}</h3>
          <span className={"tag " + (connected ? "pill done" : "")}>
            {iteration ? (finished ? "已结束" : "自动刷新") : connected ? "● 已连接" : "○ 未连接"}
          </span>
        </div>
        <div className="ev-actions">
          <strong>运行 #{runId}</strong>
          {iteration && <span role="status">
            {PHASE_LABELS[iteration.phase] || "已提交"} · {iteration.current_round} / {iteration.max_rounds} 轮
          </span>}
          {iteration?.max_micro_cny != null && <span>本次迭代金额上限 {money(iteration.max_micro_cny)}</span>}
          {iteration?.phase === "failed" && (
            <div role="alert" className="form-error">
              {budgetReason(iteration.stop_reason) || "迭代未完成，请查看运行日志。"}
              {iteration.amount && <p>实际发出 {iteration.amount.sent} 次，已结算估算 {money(iteration.amount.spent_micro_cny)}
                {iteration.amount.pending_micro_cny > 0 && <>，另有未结算预留 {money(iteration.amount.pending_micro_cny)}</>}。</p>}
              <a href={"#report/" + iteration.source_run_id}>返回来源评测核对设置</a>
            </div>
          )}
          {(iteration?.phase === "completed" || currentPhase === "completed") &&
            <a className="btn" href={"#report/" + runId}>查看优化报告 →</a>}
          {watching ? (
            <button className="btn" onClick={stopWatch}>
              断开
            </button>
          ) : !finished && (
            <button className="btn primary" onClick={startWatch} disabled={!runId}>
              {iteration ? "查看实时日志" : "开始监控"}
            </button>
          )}
        </div>
      </div>

      {watching && (
        <>
          <div className="card" style={{ marginBottom: 16 }}>
            <div className="head">
              <h3>运行进度</h3>
              <b>{progressPct}%</b>
            </div>
            <div className="progress" style={{ height: 8, background: "var(--line)", borderRadius: 10, overflow: "hidden", marginBottom: 16 }}>
              <div style={{
                width: progressPct + "%",
                height: "100%",
                background: "linear-gradient(90deg, var(--cyan), var(--purple))",
                borderRadius: 10,
                transition: "width 0.5s",
              }} />
            </div>

            <div className="flow" style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 16 }}>
              {PHASE_ORDER.filter(p => p !== "completed").map((phase, idx) => {
                const done = idx < currentPhaseIdx;
                const active = idx === currentPhaseIdx;
                return (
                  <span key={phase} style={{
                    padding: "4px 10px",
                    borderRadius: 20,
                    fontSize: 11,
                    background: active ? "var(--cyan)" : done ? "var(--green)" : "var(--panel2)",
                    color: active ? "#07111f" : done ? "#07111f" : "var(--muted)",
                    opacity: active || done ? 1 : 0.5,
                  }}>
                    {PHASE_LABELS[phase] || phase}
                  </span>
                );
              })}
            </div>

            {latestEvent && (
              <div className="mini-metrics" style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 12 }}>
                <div><small>当前轮次</small><b>{latestEvent.round_num} / {latestEvent.max_rounds}</b></div>
                <div><small>候选版本</small><b>{latestEvent.candidates_count}</b></div>
                <div><small>Token 消耗</small><b>{(latestEvent.tokens_consumed / 1000).toFixed(0)}K</b></div>
                <div><small>最佳评分</small><b>{latestEvent.best_score?.toFixed(3) || "-"}</b></div>
              </div>
            )}
          </div>

          <div className="card">
            <div className="head">
              <h3>实时事件日志</h3>
              <span className="tag">{events.length} events</span>
            </div>
            <div className="console" style={{
              maxHeight: 400, overflow: "auto",
              fontFamily: "monospace", fontSize: 12,
              background: "var(--panel2)",
              borderRadius: 10, padding: 12,
            }}>
              {events.map((evt, i) => (
                <div key={i} style={{ padding: "2px 0", color: "var(--muted)" }}>
                  <span style={{ color: "var(--cyan)" }}>[{evt.timestamp?.slice(11, 19) || ""}]</span>
                  {" "}
                  <span style={{ color: "var(--text)" }}>{PHASE_LABELS[evt.phase] || evt.phase}</span>
                  {" — "}
                  {evt.message}
                </div>
              ))}
              {events.length === 0 && (
                <div style={{ color: "var(--muted)" }}>等待事件...</div>
              )}
            </div>
          </div>
        </>
      )}

      {!watching && (
        <div className="card">
          <p style={{ color: "var(--muted)", textAlign: "center", padding: 40 }}>
            输入 Run ID 并点击「开始监控」以查看实时优化进度。
          </p>
        </div>
      )}
    </section>
  );
}
