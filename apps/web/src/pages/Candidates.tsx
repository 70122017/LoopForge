import { useEffect, useState } from "react";
import { api, Candidate } from "../hooks/useApi";

import RunPicker, { rememberRun } from "../components/RunPicker";

function resultLabel(value: boolean | null) {
  if (value === null) return "未执行";
  return value ? "通过" : "未通过";
}

export default function Candidates({ requested }: { requested?: number|string }) {
  return <section className="view active">
    <RunPicker view="candidates" requested={requested}>
      {id => <CandidateList loadedRunId={id} />}
    </RunPicker>
  </section>;
}

function CandidateList({ loadedRunId }: { loadedRunId: number }) {
  const [candidates, setCandidates] = useState<Candidate[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    api.listCandidates(loadedRunId).then(list => {
      if (active) { setCandidates(list); rememberRun(loadedRunId); }
    }).catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [loadedRunId]);
  if (error) return <div className="card error-card">{error}</div>;
  if (!candidates) return <p>正在读取候选…</p>;

  const paretoCount = candidates.filter((item) => item.is_pareto_optimal).length;
  const regressionCount = candidates.filter((item) => item.regression_passed).length;

  return (
    <>
        <div className="grid stats candidate-stats">
          <div className="card stat"><div className="stat-label">Run</div><div className="stat-value">#{loadedRunId}</div></div>
          <div className="card stat"><div className="stat-label">候选版本</div><div className="stat-value">{candidates.length}</div></div>
          <div className="card stat"><div className="stat-label">Pareto 前沿</div><div className="stat-value">{paretoCount}</div></div>
          <div className="card stat"><div className="stat-label">回归通过</div><div className="stat-value">{regressionCount}</div></div>
        </div>

      {candidates.length === 0 && (
        <div className="card empty-state">该 Run 暂无候选版本；运行可能仍在基线或反思阶段。</div>
      )}

      <div className="candidate-list">
        {candidates.map((candidate) => (
          <article className={"card candidate-card" + (candidate.is_pareto_optimal ? " pareto" : "")} key={candidate.id}>
            <div className="head">
              <div>
                <div className="eyebrow">Candidate #{candidate.id} · {candidate.mutation_strategy === "manual" ? "手工提供" : "Round " + candidate.round_number}</div>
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
            <a className="btn compare-link" href={"#report/" + loadedRunId + "/" + candidate.id}>与基线逐题对比 →</a>
            {candidate.content && <details><summary>查看候选内容</summary><pre className="code-block">{candidate.content}</pre></details>}
          </article>
        ))}
      </div>
    </>
  );
}
