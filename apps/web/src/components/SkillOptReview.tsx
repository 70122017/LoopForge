import type { Candidate, OptimizationReport } from "../hooks/useApi";
import IterationRisk, { type DeliveryRisk } from "./IterationRisk";
import IterationChanges, { type EditEvidence, type Evidence, type RoundEvidence, validationLabel } from "./IterationChanges";

interface Changes {
  fixed: number[];
  regressed: number[];
  remaining: number[];
  lost_checks: { case_id: number; fields: string[] }[];
}

interface Attempt extends EditEvidence {
  calls?: { stage: string; output_limits?: {
    requested: number | null; authorized: number | null; effective: number | null;
  } }[];
  gap?: string;
  lr_decision?: { available_update_items: number; learning_rate: number; reasoning?: unknown; fallback: boolean };
  edit_statuses?: string[];
  analysis?: string[];
  reasoning?: string;
  pairs?: Record<string, { wrong_fields: string[]; failed_output: string; expected: string }>;
  parent_candidate_id: number | null;
  development?: Changes;
  validation?: Changes;
  from_original?: { development: Changes; validation: Changes };
  edits?: { target?: unknown; content?: unknown; diagnosis?: Record<string, unknown> }[];
  feedback_sent_next?: { counterexamples: { case: string; question: string; before: string; after: string; expected: string }[] };
}

const labels: Record<string, string> = {
  autonomous_zero: "决定保留父稿",
  rejected: "拒稿", incomplete_rollout: "作答未完成", protection_failed: "保护项检查失败",
  accepted: "保留修改", constraints: "未满足约束", regression: "发现退化，回退",
  unconfirmed_diagnosis: "未修复引用的错例", insufficient_gain: "验证增益不足",
  duplicate: "重复提案", unchanged: "正文未改变", unsafe_edit: "修改未通过检查",
  skip_no_patches: "缺少修改依据", invalid_response: "改稿响应无效", budget_exhausted: "预算已用尽",
  execution_error: "作答异常，停止修改",
  target_reached: "已达标", no_supported_prompt_change: "缺少修改依据",
};

function Counts({name, data}: {name: string; data: Changes}) {
  return <p>{name} · 修复 {data.fixed.length} 题 · 退化 {data.regressed.length} 题 · 仍错 {data.remaining.length} 题
    {data.lost_checks.map(row => <span key={row.case_id}> · 第 #{row.case_id} 题丢失检查 {row.fields.join("、")}</span>)}
  </p>;
}

// Treat rejected model edits as untrusted data, including the types of individual fields.
function text(x: unknown) { return typeof x === "string" ? x : ""; }

interface Track {
  after_second: number | null;
  continuous: boolean | null;
}

interface Assessment {
  selection?: { snapshots: { original: string; final: string | null } };
  coverage: {
    status: "measured" | "partial" | "unmeasured";
    reason: string | null;
    questions: number;
    repeats: number;
    stability_measured: boolean;
  };
  research: { final_minus: { original: {
    net: number; fixed: number; harmed: number; critical_losses: unknown[];
  } | null } } | null;
  trajectory: {
    rounds: (RoundEvidence & {
      best: string | null; working: string | null; ordinary: string | null;
      best_score: number | null; working_score: number | null; ordinary_score: number | null;
    })[];
    best?: Track;
    working?: Track;
  };
}

const coverageReasons: Record<string, string> = {
  interrupted: "运行中断，独立验收未完成。",
  no_admission: "没有候选稿入选，未做独立验收。",
  original_retained: "有修改被接受，验证最佳稿仍为原稿，未做独立验收。",
  incomplete_acceptance: "独立验收答卷不完整。",
  same_body: "训练推荐稿与原稿正文相同，无法衡量改稿收益。",
  missing_intermediate: "部分中间稿没有独立验收答卷。",
};

const signed = (n: number) => (n > 0 ? "+" : "") + n;

function progress(track?: Track) {
  if (track?.after_second == null) return "未测";
  const delta = signed(track.after_second) + " 题次";
  const continuous = track.continuous == null ? "未测" : track.continuous ? "是" : "否";
  return <>净变化 {delta} · 连续提升 {continuous}</>;
}

function AcceptanceReview({ data }: { data: Assessment }) {
  const { coverage, trajectory } = data;
  const compared = data.research?.final_minus?.original;
  const total = coverage.status === "unmeasured" ? 0 : coverage.questions * coverage.repeats;
  // Only identify equal text within this table. These labels are not candidate IDs.
  const snapshots = data.selection?.snapshots;
  const ids = new Map<string, number>();
  function cell(body: string | null, hits: number | null) {
    if (!body) return "未记录";
    const role = body === snapshots?.original ? "同原稿" : body === snapshots?.final ? "同训练推荐稿" : null;
    if (!role && !ids.has(body)) ids.set(body, ids.size + 1);
    return <>{role || "正文 " + ids.get(body)} · {total > 0 && hits != null ? hits + "/" + total : "未测"}</>;
  }
  return <section className="card skillopt-review">
    <div className="head"><h3>逐轮独立验收</h3><span className="tag">
      {{measured: "已测", partial: "部分已测", unmeasured: "未测"}[coverage.status]}
    </span></div>
    {total > 0 && compared && <p><b>训练推荐稿对比原稿</b>　答对净变化 {signed(compared.net)} 题次 · 修复 {compared.fixed} 题次
      {" "}· 误伤 {compared.harmed} 题次 · 受保护项退化 {compared.critical_losses?.length ?? "未测"} 题次</p>}
    <p className="task-hint">
      {total > 0 && <>验收 {coverage.questions} 题，每题 {coverage.repeats} 遍。分数为答对题次 / 总题次。</>}
      {coverage.reason && coverageReasons[coverage.reason]}
      {!coverage.stability_measured && "复答稳定性未测。"}
    </p>
    {trajectory?.rounds?.length > 0 && <>
      <p>当时验证最佳稿按验证成绩选出。实际工作稿是本轮结束时继续使用的版本。表中同名稿件正文相同，共用验收结果。</p>
      <div className="ev ev-scroll">
        <table aria-label="各轮保留正文及独立验收成绩">
          <thead><tr><th>轮次</th><th>普通步保留稿</th><th>当时验证最佳稿</th><th>实际工作稿</th></tr></thead>
          <tbody>{trajectory.rounds.map(row => <tr key={row.round}>
            <th scope="row">第 {row.round} 轮</th>
            <td>{cell(row.ordinary, row.ordinary_score)}</td>
            <td>{cell(row.best, row.best_score)}</td>
            <td>{cell(row.working, row.working_score)}</td>
          </tr>)}</tbody>
        </table>
      </div>
      {trajectory.rounds.length > 2 && <p>
        <b>第二轮后</b>　当时验证最佳稿 {progress(trajectory.best)}<br />
        实际工作稿 {progress(trajectory.working)}
      </p>}
    </>}
  </section>;
}

export default function SkillOptReview({ report }: { report: OptimizationReport }) {
  const comparison = report.candidate_comparison;
  if (!comparison || Array.isArray(comparison)) return null;
  const search = comparison.search as Search | undefined;
  const assessment = comparison.assessment as Assessment | undefined;
  return <>
    {!!comparison.business_risk && <IterationRisk data={comparison.business_risk as DeliveryRisk} />}
    <IterationChanges search={search} rounds={assessment?.trajectory?.rounds} />
    {assessment?.coverage && <AcceptanceReview data={assessment} />}
    <RoundDetails search={search} />
  </>;
}

function RoundDetails({ search }: { search?: Search }) {
  if (!search?.attempts?.length || !["paired_patch_v1", "autonomous_patch_v2", "official_defaults_v1"].includes(search.review_protocol || "")) return null;
  const final = search.upstream?.final_validation_batch;
  return <section className="card skillopt-review">
    <div className="head"><h3>逐轮修改依据</h3><span className="tag">SkillOpt</span></div>
    <p className="task-hint">每轮与当时保留的版本比较。D 编号指本次开发题，验证结果只用于筛选。最终采用建议见报告顶部。</p>
    {final != null && <p>末稿{search.upstream?.current_version_id && "版本 #" + search.upstream.current_version_id}
      {validationLabel(search, final, search.upstream?.final_validation_reused ? "末稿验证（复用）" : "末次复验")}
    </p>}
    {search.attempts.map(step => <details key={step.round} open={!!step.gap}>
      <summary>第 {step.round} 轮 · {step.parent_candidate_id ? "基于候选 #" + step.parent_candidate_id : "基于原稿"}
        {step.candidate_id ? " → 候选 #" + step.candidate_id : ""}
        {step.candidate_id && validationLabel(search, step.validation_batch, "选稿验证", step.candidate_id)} · <b>{labels[step.decision] || step.decision}</b></summary>
      {step.edit_statuses?.includes("applied_insert_after_fallback_append") &&
        <p>插入位置未找到，SkillOpt 将该条追加至文末。是否入选见本轮决定。</p>}
      {step.edit_statuses?.includes("applied_insert_after_fallback_before_protected_region") &&
        <p>插入位置未找到，SkillOpt 将该条插在保护区之前。</p>}
      {step.gap && <p>{step.gap}</p>}
      {step.calls?.some(call => call.output_limits) && <details>
        <summary>分析与改稿输出上限（Token）</summary>
        {step.calls.map(({ stage, output_limits: limit }, i) => limit && <p key={i}>
          第 {i + 1} 次（{stage}） · 官方请求 {limit.requested ?? "未指定"} · 授权 {limit.authorized ?? "未设置"} · 实际发送 {limit.effective ?? "未记录"}
        </p>)}
      </details>}
      {step.lr_decision && !step.lr_decision.fallback && <p>
        合并后 {step.lr_decision.available_update_items} 条建议 · 自主选择 {step.lr_decision.learning_rate} 条
        {step.edit_statuses && <> · 补丁实际应用 {step.edit_statuses.filter(s => s.startsWith("applied")).length} 条</>}
        <br />{text(step.lr_decision.reasoning)}
      </p>}
      {step.analysis?.map((note, i) => <p key={i}>{text(note)}</p>)}
      {step.development && <Counts name="开发" data={step.development} />}
      {step.validation && <Counts name="验证" data={step.validation} />}
      {step.parent_candidate_id && step.from_original && <Counts name="验证对比原稿" data={step.from_original.validation} />}
      {step.edits?.map((e, i) => {
        const pair = step.pairs?.[text(e.diagnosis?.failure)];
        return <div key={i}>
        {pair && <pre className="code-block">实际输出　{pair.failed_output}{"\n"}预期输出　{pair.expected}
          {pair.wrong_fields?.length ? "\n错误字段　" + pair.wrong_fields.join("、") : ""}</pre>}
        <pre className="code-block">{step.edit_statuses?.[i] ? step.edit_statuses[i] + "\n" : ""}{text(e.target) || "未引用原文"}{"\n→ "}{text(e.content) || "（无替换文本）"}</pre>
        {e.diagnosis && <><p>错例 {text(e.diagnosis.failure)} · 对照 {text(e.diagnosis.control)}　{text(e.diagnosis.difference)}</p>
          <p>{text(e.diagnosis.basis)} {text(e.diagnosis.effect)}</p>
          <p>需保留 · {text(e.diagnosis.preserve)}</p>
          {text(e.diagnosis.adjustment) && <p>本轮调整 · {text(e.diagnosis.adjustment)}</p>}</>}
      </div>;})}
      {step.feedback_sent_next?.counterexamples.map(row => <div key={row.case}>
        <b>开发反例 {row.case} · {row.question}</b>
        <pre className="code-block">原输出　{row.before}{"\n"}改后　　{row.after}{"\n"}预期　　{row.expected}</pre>
      </div>)}
    </details>)}
  </section>;
}

interface Search extends Evidence {
  review_protocol?: string;
  selection?: string;
  training_complete?: boolean;
  upstream?: { final_validation_batch?: number; final_validation_reused?: boolean; current_version_id?: number };
  attempts?: Attempt[];
}

function score(value: unknown, count: unknown) {
  if (typeof value !== "number") return "未记录";
  if (typeof count === "number" && count > 0 && Math.abs(value * count - Math.round(value * count)) < 1e-7)
    return Math.round(value * count) + "/" + count;
  return (value * 100).toFixed(1) + "%";
}

const money = (micro: number) => "¥" + (micro / 1e6).toFixed(6);
const costNames = {once: "一次改稿及复测", extra: "额外版本验收", failed: "失败请求"};

function Usage({report}: {report: OptimizationReport}) {
  const u = report.resource_consumption;
  const costs = report.receipt_audit?.costs;
  const amount = u?.amount as { max_micro_cny: number; pending_micro_cny: number } | undefined;
  if (!u || typeof u.target_calls !== "number" || typeof u.optimizer_calls !== "number")
    return <p>本站未记录完整用量。</p>;
  return <>
    <p><b>本站用量</b>　{u.target_calls + u.optimizer_calls} 次请求（作答 {u.target_calls}，优化 {u.optimizer_calls}）
      {typeof u.retries_included === "number" && <> · 其中重试 {u.retries_included} 次</>}
      {typeof u.total_tokens === "number" ? <> · {u.total_tokens.toLocaleString("zh-CN")} Token</> : " · Token 未知"}
      {typeof u.input_tokens === "number" && typeof u.output_tokens === "number" &&
        <>（输入 {u.input_tokens.toLocaleString("zh-CN")}，输出 {u.output_tokens.toLocaleString("zh-CN")}）</>}
      {typeof u.elapsed_seconds === "number" && <> · 运行 {u.elapsed_seconds.toFixed(2)} 秒</>}
      {amount && <> · 本次迭代金额上限 <b>{money(amount.max_micro_cny)}</b>
        {amount.pending_micro_cny > 0 && <> · 待结算预留 {money(amount.pending_micro_cny)}</>}</>}
      {costs ? <> · 费用估算上限 <b>{money(costs.site.micro_cny)}</b></>
        : typeof u.estimated_micro_cny === "number"
          ? <> · 按确认单价估算费用 <b>{money(u.estimated_micro_cny)}</b></> : " · 费用未知"}</p>
    {costs && <details>
      <summary>另列费用 · 以下请求未计入本站用量</summary>
      {(Object.keys(costNames) as (keyof typeof costNames)[]).map(k => <p key={k}>
        {costNames[k]}　{costs[k].calls} 次 · {costs[k].tokens.toLocaleString("zh-CN")} Token · {money(costs[k].micro_cny)}
      </p>)}
      <p className="muted">按本次回执的高峰未命中价估算。含本站的完整对照共
        {Object.values(costs).reduce((n, row) => n + row.calls, 0)} 次，合计
        {money(Object.values(costs).reduce((n, row) => n + row.micro_cny, 0))}。
        本站请求耗时累计 {(costs.site.ms / 1000).toFixed(2)} 秒，包含恢复前的请求，页面运行时长按本次运行记录。</p>
    </details>}
  </>;
}

interface DecisionProps {
  report: OptimizationReport;
  summary: Record<string, unknown>;
  winnerId?: number;
  candidates: Candidate[];
}

export function IterationDecision({ report, summary: s, candidates, winnerId }: DecisionProps) {
  const comparison = report.candidate_comparison;
  const search = comparison && !Array.isArray(comparison) ? comparison.search as Search : undefined;
  const gepa = s.optimizer_engine === "gepa";
  const official = gepa || search?.selection === "skillopt.evaluate_gate:hard";
  const winner = candidates.find(c => c.id === winnerId);
  const audit = report.receipt_audit;
  const reasons = [s.locked_test_constraint_violations, s.locked_test_regression_violations]
    .flatMap(v => Array.isArray(v) ? v.filter(x => typeof x === "string") : []);
  const assessment = comparison && !Array.isArray(comparison) ? comparison.assessment as Assessment : undefined;
  // Older GEPA reports only recorded failed deliveries in the constraint list.
  const incomplete = Boolean(s.locked_test_incomplete_reason) ||
    assessment?.coverage?.reason === "incomplete_acceptance" ||
    reasons.some(reason => /^locked test case .+ execution failed:|锁定验收的基线执行不完整/.test(reason));
  const validated = typeof s.locked_test_passed === "boolean";
  return <>
    <p><b>{official ? "官方选稿" : "本站训练结果"}</b>　{search?.training_complete === false && "训练中断，尚未完成选稿。暂存结果为"}
      {winnerId ? <>{winner ? "第 " + winner.round_number + " 轮" : ""}候选 #{winnerId}</> : "原稿"}</p>
    <p><b>验证成绩</b>　原稿 {score(s.baseline_score, s.validation_case_count)}
      {winnerId && <> → 候选 #{winnerId} {score(s.validation_winner_score, s.validation_case_count)}</>}
      {gepa && s.validation_risk_passed === false && "。未通过站内验证风险检查，建议保留原稿。"}
    </p>
    <p><b>独立验收</b>　{incomplete ? "答卷不完整，无法成对核算 · " : validated && typeof s.locked_test_candidate_score === "number" &&
      <>{score(s.locked_test_baseline_score, s.locked_test_case_count)} → {score(s.locked_test_candidate_score, s.locked_test_case_count)} · </>}
      {audit && !incomplete && <>修复 {audit.fixed} 题 · 整题退化 {audit.regressed} 题 · </>}
      {validated ? s.locked_test_passed ? "通过" : "未通过" : "未完成独立验收"}
      {gepa && !incomplete && s.locked_partition_role === "one_shot_acceptance_gate" && <>
        {validated ? "。原稿与验证最佳稿各测一遍，复答稳定性未测。" : !winnerId && "。验证最佳为原稿，未使用独立验收题。"}
      </>}
    </p>
    {reasons.length > 0 && <p className="delivery-reason">{reasons.join("。")}
      {audit && Object.entries(audit.lost_checks).map(([id, fields]) =>
        <span key={id}> · {id} 原先正确的「{fields.map(f => f.replace(/^\//, "")).join("、")}」未通过</span>)}
    </p>}
    {audit && <p className="muted">额外对照 · 首个入选稿答对 {audit.first_correct}/{String(s.locked_test_case_count)} 题，训练保留稿相对首稿修复 {audit.vs_first.fixed} 题、整题退化 {audit.vs_first.regressed} 题。</p>}
    <Usage report={report} />
  </>;
}

export function SkillOptDelivery({ report, summary: s, candidates, winnerId, source, stop }: DecisionProps & {
  source: string; stop: string | null;
}) {
  const winner = candidates.find(c => c.id === winnerId);
  const accepted = report.recommended_candidate_id;
  const result = accepted ? "建议采用候选 #" + accepted : "建议保留原稿";
  return <section className="card skillopt-review delivery">
    <div className="eyebrow">Run #{report.run_id} · SkillOpt · {source}</div>
    <h2>{result}</h2>
    <IterationDecision report={report} summary={s} candidates={candidates} winnerId={winnerId} />
    {s.evaluation_mode === "demo" && <p>演示结果仅供参考。</p>}
    <p className="muted">{stop}</p>
    <details>
      <summary>查看交付正文 · {accepted ? "候选 #" + accepted : "原稿"}</summary>
      <pre className="code-block">{(accepted ? report.recommended_content : report.original_content) || "未取得正文"}</pre>
    </details>
    {winnerId && <details>
      <summary>{accepted ? "对照原稿" : "查看训练保留稿 #" + winnerId + " · 未交付"}</summary>
      <pre className="code-block">{(accepted ? report.original_content : winner?.content) || "未取得正文"}</pre>
    </details>}
  </section>;
}
