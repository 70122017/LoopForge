import { useEffect, useState } from "react";
import { api, Candidate, OptimizationReport } from "../hooks/useApi";

import { budgetReason } from "../components/AmountLimit";
import SkillOptReview, { IterationDecision, SkillOptDelivery } from "../components/SkillOptReview";
import { IterationApproval } from "../components/EvaluationApproval";
import RunPicker, { rememberRun } from "../components/RunPicker";
import { ArchivedReviews, RunReview, SingleReview } from "../components/Review";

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
    run_mode: "运行模式", grader: "评分规则", execution_source: "执行方式",
    optimizer_engine: "优化器", optimizer_version: "实现版本", optimizer_selection: "父版本选择",
    optimizer_seed: "优化种子", validation_winner_id: "验证入选候选", validation_winner_score: "验证入选得分",
    validation_risk_passed: "入选稿通过站内验证风险检查",
    locked_test_baseline_score: "原稿独立验收得分", locked_test_candidate_score: "入选稿独立验收得分",
    locked_test_regression_violations: "独立验收退化项", locked_test_constraint_violations: "独立验收未满足项",
    locked_test_incomplete_reason: "验收中断原因",
    target_calls: "作答请求", optimizer_calls: "优化及评分请求", retries_included: "其中重试",
    target_model_tokens: "作答 Token", optimizer_and_judge_tokens: "优化及评分 Token",
    input_tokens: "输入 Token", output_tokens: "输出 Token",
    estimated_micro_cny: "估算费用（元）",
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

export default function Report({ requested, candidateId, archive }: {
  requested?: number|string; candidateId?: number; archive: boolean;
}) {
  return <section className="view active">
    <nav className="report-tabs" aria-label="报告来源">
      <a href="#report" aria-current={!archive ? "page" : undefined}>运行报告</a>
      <a href="#report/archive" aria-current={archive ? "page" : undefined}>历史实验与导入</a>
    </nav>
    {archive ? <ArchivedReviews /> :
      <RunPicker view="report" requested={requested}>
        {id => <RunReport id={id} candidateId={candidateId} />}
      </RunPicker>}
  </section>;
}

interface Cohort {
  planned: number;
  unchanged: string[];
  accuracy: Record<string, number | null>;
  pairs: Record<string, {paired: number; fixed: number; regressed: number; missing: number; net_pp: number | null; families: number; family_interval_pp: number[] | null}>;
  acceptance_budget: {calls: {target: number}; tokens_used: number; retries_included: number};
}

function CohortReport({ data }: { data: Cohort }) {
  const usage = data.acceptance_budget;
  const complete = Object.values(data.pairs).every(row => row.paired === data.planned);
  function accuracy(n: number | null) {
    if (n == null) return "—";
    const count = complete ? `${Math.round(n * data.planned)}/${data.planned} ` : "";
    return count + (100 * n).toFixed(1) + "%";
  }
  return <div className="card">
    <div className="head"><h3>四组统一验收 · {data.planned} 题</h3></div>
    <p className="task-hint">A 原版 · B LoopRunner · C GEPA Current Best · D GEPA Pareto。三组共用同一次原版作答。推荐候选还须通过退化检查，且相对原版的区间下限须大于 0。</p>
    <dl className="detail-list">
      <div><dt>有效作答准确率</dt><dd>{Object.entries(data.accuracy).map(([arm, n]) =>
        `${arm} ${accuracy(n)}${data.unchanged.includes(arm) ? "（沿用 A）" : ""}`).join(" · ")}</dd></div>
      {Object.entries(data.pairs).map(([pair, row]) => <div key={pair}>
        <dt>{pair} · {row.paired}/{data.planned} 配对</dt>
        <dd>修复 {row.fixed} · 退化 {row.regressed} · 缺失 {row.missing} · 净变化 {row.net_pp == null ? "—" : row.net_pp.toFixed(2) + " 个百分点"}
          <br/>{row.families} 个题族重采样的 95% 区间为 {row.family_interval_pp ? row.family_interval_pp.map(v => v.toFixed(2)).join(" 至 ") + " 个百分点" : "数据不足"}</dd>
      </div>)}
      <div><dt>共享验收用量</dt><dd>{usage.calls.target} 次作答（含 {usage.retries_included} 次重试） · {usage.tokens_used} Token</dd></div>
    </dl>
  </div>;
}

function RunReport({ id, candidateId }: { id: number; candidateId?: number }) {
  const [report, setReport] = useState<OptimizationReport | null>(null);
  const [candidates, setCandidates] = useState<Candidate[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    Promise.allSettled([api.getReport(id), api.listCandidates(id)]).then(([summary, list]) => {
      if (!active) return;
      const errors = [];
      if (summary.status === "fulfilled") setReport(summary.value);
      else errors.push(summary.reason.message === "Report not yet generated" ? "该运行尚未生成优化报告。" : summary.reason.message);
      if (list.status === "rejected") errors.push(list.reason.message);
      setCandidates(list.status === "fulfilled" ? list.value : []);
      if (summary.status === "fulfilled" || (list.status === "fulfilled" && list.value.length)) rememberRun(id);
      setError(errors.join(" "));
    });
    return () => { active = false; };
  }, [id]);
  if (!candidates) return <p>正在读取报告…</p>;

  const summary = normalizeSummary(report?.summary ?? null);
  const skillopt = summary.optimizer_engine === "skillopt";
  const singleGepa = summary.optimizer_engine === "gepa" && "validation_risk_passed" in summary;
  const winner = (skillopt || singleGepa) && typeof summary.validation_winner_id === "number" ? summary.validation_winner_id : undefined;
  const fixed = summary.run_mode === "evaluate" || summary.run_mode === "compare";
  const versions = (summary.versions ?? []) as {passed: number; planned: number; scored: number; errors: number; version: string; mean: number | null}[];
  const source = summary.execution_source;
  const sourceName = source === "replay" ? "本地回放 · 未调用模型"
    : source === "llm_classifier" ? "模型作答" : source === "mock" || source === "mock_skill" ? "模拟执行 · 仅作演示" : "";
  const headlineKeys = ["baseline_score", "best_score", "improvement", "total_rounds", "total_candidates", "locked_test_passed"];
  const headlineEntries = headlineKeys
    .filter((key) => Object.prototype.hasOwnProperty.call(summary, key))
    .map((key) => [key, summary[key]] as const);
  const resourceEntries = Object.entries(report?.resource_consumption || {})
    .filter(([, value]) => typeof value !== "object");
  const cohort = report?.resource_consumption?.cohort as Cohort | undefined;

  const stopReasons: Record<string, string> = {
    no_improvement: "停止原因 · 连续多轮没有进一步提升",
    max_rounds_reached: "停止原因 · 已达到设定轮数",
    target_reached: "停止原因 · 开发题和验证题均已通过",
    incomplete_rollout: "停止原因 · 作答未完成，已停止改稿",
    no_supported_prompt_change: "停止原因 · 暂无充分证据支持继续改写",
  };
  const stop = report?.stop_reason_detail;
  const recommended = summary.recommendation === "use_candidate"
    || (!summary.recommendation && report?.recommended_candidate_id != null);
  return <>
      {error && <div className="card lookup-card">{error}</div>}
      {report && fixed && <div className="card report-verdict">
        <div>
          <div className="eyebrow">Run #{report.run_id} · {sourceName}</div>
          <h2>{summary.run_mode === "compare" ? "固定版本对比" : "单版本评测"}</h2>
          <p>没有自动改写或替换版本。通过数按完整题单展示，执行失败单列。</p>
        </div>
        <div className="fixed-results">{versions.map((v, i) => <div key={v.version}>
          <span className="muted">{i === 0 ? "原版" : "第二版"} · {v.version}</span>
          <strong>{v.passed} / {v.planned} 通过</strong>
          <small>执行失败 {v.errors} · 平均分 {displayValue(v.mean)}</small>
        </div>)}</div>
      </div>}
      {report && skillopt && <SkillOptDelivery report={report} summary={summary} source={sourceName}
        winnerId={winner} candidates={candidates} stop={stop ? budgetReason(stop) || stopReasons[stop] || stop : null} />}
      {report && !fixed && !skillopt && (
          <div className="card report-verdict">
            <div>
              <div className="eyebrow">Run #{report.run_id} · {singleGepa && "GEPA · "}{sourceName || "原运行推荐"}</div>
              <h2>{summary.recommendation === "pending_acceptance" ? "已冻结结果，等待统一验收" :
                summary.recommendation === "acceptance_in_progress" ? "正在统一验收" :
                summary.recommendation === "acceptance_incomplete" ? "统一验收未完成，不作推荐" :
                singleGepa ? (recommended ? "建议采用改稿 #" + report.recommended_candidate_id : "建议保留原稿") :
                recommended ? "原运行推荐候选 #" + report.recommended_candidate_id : "原运行建议保留基线"}</h2>
              <p>{stop ? budgetReason(stop) || stopReasons[stop] || stop : "运行已完成"}</p>
              {singleGepa && <IterationDecision report={report} summary={summary} candidates={candidates} winnerId={winner} />}
              {summary.evaluation_mode === "demo" && <p>训练和验证共用题目，缺少独立验收。</p>}
            </div>
            <div className="recommendation-badge">{summary.recommendation === "pending_acceptance" ? "待验收" : report.recommended_version_label || "Baseline"}</div>
          </div>

      )}
      {cohort && <CohortReport data={cohort} />}
      {report?.run_id === id && winner && <IterationApproval report={report} />}
      {report && <SkillOptReview report={report} />}
      {candidates.length > 0 ?
        <RunReview run={id} candidates={candidates} requested={candidateId} winner={winner} recommended={report?.recommended_candidate_id} />
        : report && <SingleReview run={id} />}
      {report && (
        <>
          {skillopt && <details className="card skillopt-review">
            <summary>查看原始报告数据</summary>
            <pre className="code-block">{JSON.stringify({ summary, usage: report.resource_consumption,
              trends: report.metric_trends, comparison: report.candidate_comparison }, null, 2)}</pre>
          </details>}
          {!skillopt && <>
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
                {Object.entries(summary).filter(([key]) => key !== "versions").map(([key, value]) => (
                  <div key={key}><dt>{titleForKey(key)}</dt><dd>{typeof value === "object" ? JSON.stringify(value) : displayValue(value)}</dd></div>
                ))}
              </dl>
            </div>
            <div className="card">
              <div className="head"><h3>{cohort ? "本组搜索消耗（不含共享验收）" : "资源消耗"}</h3></div>
              {resourceEntries.length > 0 ? (
                <dl className="detail-list">
                  {resourceEntries.map(([key, value]) => <div key={key}><dt>{titleForKey(key)}</dt>
                    <dd>{key === "estimated_micro_cny" && typeof value === "number"
                      ? (value / 1e6).toFixed(6) : displayValue(value)}</dd></div>)}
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
          </>}
        </>
      )}
    </>;
}
