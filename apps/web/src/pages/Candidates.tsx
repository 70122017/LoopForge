import { useState } from "react";
import { api, Candidate, useApi } from "../hooks/useApi";

function defaultRunId() {
  try {
    return localStorage.getItem("loopforge-last-run-id") || "";
  } catch {
    return "";
  }
}

function resultLabel(value: boolean | null) {
  if (value === null) return "未执行";
  return value ? "通过" : "未通过";
}

export default function Candidates() {
  const { loading, error, call } = useApi();
  const [runId, setRunId] = useState(defaultRunId);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [loadedRunId, setLoadedRunId] = useState<number | null>(null);

  const loadCandidates = async () => {
    const id = Number(runId);
    if (!Number.isInteger(id) || id <= 0) return;
    const result = await call(() => api.listCandidates(id));
    if (result) {
      setCandidates(result);
      setLoadedRunId(id);
      try { localStorage.setItem("loopforge-last-run-id", String(id)); } catch {}
    }
  };

  const paretoCount = candidates.filter((item) => item.is_pareto_optimal).length;
  const regressionCount = candidates.filter((item) => item.regression_passed).length;

  return (
    <section className="view active">
      <div className="hero">
        <div>
          <div className="eyebrow">Pareto candidate pool</div>
          <h2>候选版本对比</h2>
          <p>综合准确率、时延与 Token 成本，从 Pareto 前沿中选择最符合当前目标的优化版本。</p>
        </div>
      </div>

      <div className="card lookup-card">
        <div>
          <div className="head"><h3>读取运行候选</h3></div>
          <p>输入 Run ID，读取持久化的候选版本、约束与回归结果。</p>
        </div>
        <div className="lookup-actions">
          <input className="input" type="number" min="1" placeholder="Run ID" value={runId} onChange={(e) => setRunId(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") void loadCandidates(); }} />
          <button className="btn primary" onClick={loadCandidates} disabled={loading || !runId}>{loading ? "读取中..." : "加载候选"}</button>
        </div>
      </div>

      {error && <div className="card error-card">{error}</div>}

      {loadedRunId !== null && (
        <div className="grid stats candidate-stats">
          <div className="card stat"><div className="stat-label">Run</div><div className="stat-value">#{loadedRunId}</div></div>
          <div className="card stat"><div className="stat-label">候选版本</div><div className="stat-value">{candidates.length}</div></div>
          <div className="card stat"><div className="stat-label">Pareto 前沿</div><div className="stat-value">{paretoCount}</div></div>
          <div className="card stat"><div className="stat-label">回归通过</div><div className="stat-value">{regressionCount}</div></div>
        </div>
      )}

      {loadedRunId !== null && candidates.length === 0 && (
        <div className="card empty-state">该 Run 暂无候选版本；运行可能仍在基线或反思阶段。</div>
      )}

      <div className="candidate-list">
        {candidates.map((candidate) => (
          <article className={"card candidate-card" + (candidate.is_pareto_optimal ? " pareto" : "")} key={candidate.id}>
            <div className="head">
              <div>
                <div className="eyebrow">Candidate #{candidate.id} · Round {candidate.round_number}</div>
                <h3>{candidate.version_label || "未命名版本"}</h3>
              </div>
              <div className="candidate-tags">
                {candidate.is_pareto_optimal && <span className="tag success">Pareto</span>}
                <span className="tag">{candidate.mutation_strategy}</span>
                <span className="tag">{candidate.status}</span>
              </div>
            </div>
            <div className="candidate-metrics">
              <div><small>综合得分</small><b>{candidate.composite_score?.toFixed(4) ?? "-"}</b></div>
              <div><small>硬约束</small><b className={candidate.passed_constraints ? "ok" : "bad"}>{resultLabel(candidate.passed_constraints)}</b></div>
              <div><small>回归</small><b className={candidate.regression_passed ? "ok" : candidate.regression_passed === false ? "bad" : ""}>{resultLabel(candidate.regression_passed)}</b></div>
              <div><small>平均耗时</small><b>{candidate.latency_avg_ms == null ? "-" : `${candidate.latency_avg_ms} ms`}</b></div>
              <div><small>执行数</small><b>{candidate.execution_count}</b></div>
            </div>
            {candidate.change_summary && <p className="change-summary"><b>版本变化：</b>{candidate.change_summary}</p>}
            {candidate.content && <details><summary>查看候选内容</summary><pre className="code-block">{candidate.content}</pre></details>}
          </article>
        ))}
      </div>
    </section>
  );
}
