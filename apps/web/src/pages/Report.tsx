import { useState } from "react";
import { api, OptimizationReport, useApi } from "../hooks/useApi";

function defaultRunId() {
  try {
    return localStorage.getItem("loopforge-last-run-id") || "";
  } catch {
    return "";
  }
}

function normalizeSummary(value: OptimizationReport["summary"]): Record<string, unknown> {
  if (!value) return {};
  if (typeof value === "object" && !Array.isArray(value)) return value;
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : { detail: value };
    } catch {
      return { detail: value };
    }
  }
  return {};
}

function displayValue(value: unknown) {
  if (value === null || value === undefined) return "-";
  if (typeof value === "number") return Number.isInteger(value) ? String(value) : value.toFixed(4);
  if (typeof value === "boolean") return value ? "是" : "否";
  return String(value);
}

function titleForKey(key: string) {
  const labels: Record<string, string> = {
    baseline_score: "基线得分",
    best_score: "推荐得分",
    improvement: "提升幅度",
    total_rounds: "运行轮次",
    total_candidates: "候选总数",
    recommendation: "推荐结论",
    evaluation_mode: "评估模式",
    locked_test_passed: "锁定验收",
    total_tokens: "Token 总量",
    elapsed_seconds: "总耗时（秒）",
  };
  return labels[key] || key.replace(/_/g, " ");
}

export default function Report() {
  const { loading, error, call } = useApi();
  const [runId, setRunId] = useState(defaultRunId);
  const [report, setReport] = useState<OptimizationReport | null>(null);

  const loadReport = async () => {
    const id = Number(runId);
    if (!Number.isInteger(id) || id <= 0) return;
    const result = await call(() => api.getReport(id));
    if (result) {
      setReport(result);
      try { localStorage.setItem("loopforge-last-run-id", String(id)); } catch {}
    }
  };

  const summary = normalizeSummary(report?.summary ?? null);
  const headlineKeys = ["baseline_score", "best_score", "improvement", "total_rounds", "total_candidates", "locked_test_passed"];
  const headlineEntries = headlineKeys
    .filter((key) => Object.prototype.hasOwnProperty.call(summary, key))
    .map((key) => [key, summary[key]] as const);
  const resourceEntries = Object.entries(report?.resource_consumption || {})
    .filter(([, value]) => typeof value !== "object");

  return (
    <section className="view active">
      <div className="hero">
        <div>
          <div className="eyebrow">Optimization report</div>
          <h2>优化分析报告</h2>
          <p>完整的优化过程、指标趋势、资源消耗与推荐结论。</p>
        </div>
      </div>

      <div className="card lookup-card">
        <div>
          <div className="head"><h3>读取优化报告</h3></div>
          <p>报告只展示已经持久化的结果；运行未完成时 API 会返回“尚未生成”。</p>
        </div>
        <div className="lookup-actions">
          <input className="input" type="number" min="1" placeholder="Run ID" value={runId} onChange={(e) => setRunId(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") void loadReport(); }} />
          <button className="btn primary" onClick={loadReport} disabled={loading || !runId}>{loading ? "读取中..." : "加载报告"}</button>
        </div>
      </div>

      {error && <div className="card error-card">{error}</div>}

      {report && (
        <>
          <div className="card report-verdict">
            <div>
              <div className="eyebrow">Run #{report.run_id} · Explainable recommendation</div>
              <h2>{summary.recommendation === "use_candidate" ? "建议采用候选版本" : "建议保留基线版本"}</h2>
              <p>{report.stop_reason_detail || "运行已完成"}</p>
            </div>
            <div className="recommendation-badge">{report.recommended_version_label || "Baseline"}</div>
          </div>

          {headlineEntries.length > 0 && (
            <div className="grid report-metrics">
              {headlineEntries.map(([key, value]) => (
                <div className="card stat" key={key}><div className="stat-label">{titleForKey(key)}</div><div className="stat-value report-value">{displayValue(value)}</div></div>
              ))}
            </div>
          )}

          <div className="grid two report-grid">
            <div className="card">
              <div className="head"><h3>运行摘要</h3></div>
              <dl className="detail-list">
                {Object.entries(summary).map(([key, value]) => (
                  <div key={key}><dt>{titleForKey(key)}</dt><dd>{typeof value === "object" ? JSON.stringify(value) : displayValue(value)}</dd></div>
                ))}
              </dl>
            </div>
            <div className="card">
              <div className="head"><h3>资源消耗</h3></div>
              {resourceEntries.length > 0 ? (
                <dl className="detail-list">
                  {resourceEntries.map(([key, value]) => <div key={key}><dt>{titleForKey(key)}</dt><dd>{displayValue(value)}</dd></div>)}
                </dl>
              ) : <p className="muted">暂无资源数据。</p>}
            </div>
          </div>

          {report.recommended_content && (
            <div className="card recommended-content">
              <div className="head"><h3>推荐版本内容</h3><span className="tag success">{report.recommended_version_label}</span></div>
              <pre className="code-block">{report.recommended_content}</pre>
            </div>
          )}

          {(report.metric_trends || report.candidate_comparison) && (
            <div className="grid two report-grid">
              {report.metric_trends && <div className="card"><div className="head"><h3>指标趋势</h3></div><pre className="code-block compact">{JSON.stringify(report.metric_trends, null, 2)}</pre></div>}
              {report.candidate_comparison && <div className="card"><div className="head"><h3>候选对比</h3></div><pre className="code-block compact">{JSON.stringify(report.candidate_comparison, null, 2)}</pre></div>}
            </div>
          )}
        </>
      )}
    </section>
  );
}
