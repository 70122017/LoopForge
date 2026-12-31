import { useState, useRef } from "react";
import { useIdentity } from "../Access";
import TrialReview from "./TrialReview";
import { Evaluation, request, useQuery, path } from "../hooks/evaluation";
import type { OptimizationReport } from "../hooks/useApi";
import BusinessReview, { ReviewData } from "./BusinessReview";

type Decision = "keep" | "adopt" | "hold";
type RecordSet = {
  comparison?: ReviewData | null;
  reviewer: string;
  project_id: number;
  run_id: number;
  seal: string;
  binding: string;
  versions: string[];
  skill_sha?: Record<string, string>;
  version_sha?: string[];
  metrics?: { comparable: number; fixed: number; harmed: number };
  evidence?: {
    source_run_id: number;
    source_variant: string;
    candidate_id: number;
    recommendation: string;
    acceptance_complete: boolean;
    acceptance_passed: boolean | null;
  };
  history: { revision: number; reviewer: string; at: string; decision: Decision; reason: string }[];
};

export default function EvaluationApproval({ report: r }: { report: Evaluation }) {
  const { user } = useIdentity();
  const progress = useQuery<{ can_review: boolean }>(user.admin ? null : path(r.run_id) + "/progress");
  if (!user.admin && !progress.data?.can_review) return null;
  return (
    <>
      <TrialReview report={r} />
      {r.variants.includes("V1") && r.variants.includes("V2") && <VersionApproval report={r} />}
    </>
  );
}

export function IterationApproval({ report }: { report: OptimizationReport }) {
  const result = report.candidate_comparison;
  const seal = result && !Array.isArray(result) && result.review_seal;
  if (!report.can_review_iteration || typeof seal !== "string") return null;
  return <VersionApproval key={seal} report={{ run_id: String(report.run_id), seal, source: "iteration" }} />;
}

type ReviewTarget = Evaluation | { run_id: string; seal: string; source: "iteration" };

function VersionApproval({ report: r }: { report: ReviewTarget }) {
  const { user } = useIdentity();
  const iteration = r.source === "iteration";
  const choices = { keep: "保留原稿", adopt: iteration ? "同意候选稿" : "同意第二稿", hold: "暂缓，需补充证据" };
  const current = useRef(0);
  const [token, setToken] = useState("");
  const [reason, explain] = useState("");
  const [choice, choose] = useState<Decision | "">("");
  const [data, show] = useState<RecordSet>();
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  const [saved, success] = useState(false);
  async function submit(write: boolean) {
    if (write && (!data || !choice || !reason.trim())) return;
    const requestId = ++current.current;
    wait(true);
    fail("");
    success(false);
    try {
      const url = iteration ? `/api/runs/${r.run_id}/iteration/reviews` : "/api/evaluations/reviews/" + r.run_id;
      const result = await request<RecordSet>(url, {
        token,
        ...(!iteration && { before: "V1", after: "V2" }),
        ...(write
          ? { decision: choice, reason, binding: data!.binding, revision: data!.history.length }
          : {}),
      });
      if (current.current !== requestId) return;
      if (result.seal !== r.seal || String(result.run_id) !== r.run_id) throw Error("报告已变更，请刷新。");
      if (iteration !== Boolean(result.evidence)) throw Error("审批依据与当前报告不一致。");
      show(result);
      if (write) {
        choose("");
        explain("");
        success(true);
      }
    } catch (e) {
      if (current.current !== requestId) return;
      fail((e as Error).message);
      show(undefined);
    } finally {
      wait(false);
    }
  }
  return (
    <details
      className="card ev-approval"
      onToggle={(e) => {
        if (!e.currentTarget.open) {
          current.current++;
          show(undefined);
          setToken("");
          choose("");
          explain("");
          success(false);
          fail("");
        }
      }}
    >
      <summary>
        {iteration ? "迭代审批 · 原稿与候选稿" : "版本审批 · 原稿与第二稿"}
        {["imported", "automatic"].includes(r.source) && " · 查看字段差异与风险"}
      </summary>
      <p>
        {iteration ? "审批原稿与官方选出的候选稿，不改变官方选稿或验收成绩。"
          : <>审批依据为本次完整的 V1 → V2 对比，页面筛选不改变范围。
            {r.variants.includes("V0") && "无指令对照 V0 没有可替换的正文，不参与审批。"}
          </>}
        仅记录意见，不替换原稿、不触发调用。
      </p>
      {r.source === "simulation" && <p>当前使用预设脚本，审批记录仅作演练。</p>}
      {r.source === "imported" && <p>当前只评估导入答卷，没有 Agent 实际交付证据。</p>}
      <fieldset disabled={busy} className="task-form">
        <div className="ev-line">
          {user.approval_token_required ? (
            <label>
              项目审批口令
              <input
                className="input"
                type="password"
                autoComplete="off"
                value={token}
                onChange={(e) => {
                  setToken(e.target.value);
                  show(undefined);
                  success(false);
                  fail("");
                  choose("");
                  explain("");
                }}
              />
            </label>
          ) : (
            <span>当前审批人 {user.username}</span>
          )}
          <button
            className="btn"
            disabled={user.approval_token_required && !token}
            onClick={() => submit(false)}
          >
            核对版本与审批记录
          </button>
        </div>
        {error && (
          <p role="alert" className="form-error">
            {error}
          </p>
        )}
        {data && (
          <>
            <p>
              项目 #{data.project_id} · 审批人 {data.reviewer}
              {data.metrics && <> · {data.metrics.comparable} 对，修复 {data.metrics.fixed} 次，误伤 {data.metrics.harmed} 次</>}
            </p>
            {data.evidence && <p>
              来源评测 #{data.evidence.source_run_id} · {data.evidence.source_variant} → 官方候选 #{data.evidence.candidate_id}
              {" · "}独立验收{!data.evidence.acceptance_complete ? "未完成，仅可暂缓或保留原稿" : data.evidence.acceptance_passed ? "通过" : "未通过"}
              {" · "}站内建议{data.evidence.recommendation === "use_candidate" ? "使用候选稿" : "保留原稿"}
            </p>}
            <div className="grid two">
              {data.versions.map((v, i) => (
                <details key={i}>
                  <summary>
                    {i ? (iteration ? "候选稿" : "第二稿") : "原稿"} · {(data.version_sha?.[i] ?? data.skill_sha?.[i ? "V2" : "V1"])?.slice(0, 12)}
                  </summary>
                  <pre>{v}</pre>
                </details>
              ))}
            </div>
            {data.comparison && <BusinessReview data={data.comparison} />}
            <h4>审批记录 · {data.history.length} 条</h4>
            {[...data.history].reverse().map((h) => (
              <p key={h.revision}>
                第 {h.revision} 次 · {h.at} · {h.reviewer} · {choices[h.decision]}　{h.reason}
              </p>
            ))}
            <label>
              本次意见
              <select
                className="input"
                name="decision"
                value={choice}
                onChange={(e) => {
                  choose(e.target.value as Decision);
                  success(false);
                }}
              >
                <option value="">请选择</option>
                {Object.entries(choices).map(([k, v]) => (
                  <option key={k} value={k} disabled={k === "adopt" && data.evidence?.acceptance_complete === false}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label>
              审批理由
              <textarea
                className="textarea"
                maxLength={2000}
                value={reason}
                onChange={(e) => explain(e.target.value)}
              />
            </label>
            <button className="btn primary" disabled={!choice || !reason.trim()} onClick={() => submit(true)}>
              提交审批意见
            </button>
            {saved && <p role="status">已追加审批记录，原稿未变更。</p>}
          </>
        )}
      </fieldset>
    </details>
  );
}
