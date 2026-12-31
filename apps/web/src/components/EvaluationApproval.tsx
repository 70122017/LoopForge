import { useState, useRef } from "react";
import { useIdentity } from "../Access";
import TrialReview from "./TrialReview";
import { Evaluation, request, useQuery, path } from "../hooks/evaluation";
import BusinessReview, { ReviewData } from "./BusinessReview";

const choices = { keep: "保留原稿", adopt: "同意第二稿", hold: "暂缓，需补充证据" };
type Decision = keyof typeof choices;
type RecordSet = {
  comparison: ReviewData | null;
  reviewer: string;
  project_id: number;
  run_id: number;
  seal: string;
  binding: string;
  versions: string[];
  skill_sha: Record<string, string>;
  metrics: { comparable: number; fixed: number; harmed: number };
  history: { revision: number; reviewer: string; at: string; decision: Decision; reason: string }[];
};

export default function EvaluationApproval({ report: r }: { report: Evaluation }) {
  const { user } = useIdentity();
  const progress = useQuery<{ can_review: boolean }>(user.admin ? null : path(r.run_id) + "/progress");
  if (!user.admin && !progress.data?.can_review) return null;
  return (
    <>
      <TrialReview report={r} />
      {r.variants.join(",") === "V1,V2" && <VersionApproval report={r} />}
    </>
  );
}
function VersionApproval({ report: r }: { report: Evaluation }) {
  const { user } = useIdentity();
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
      const result = await request<RecordSet>("/api/evaluations/reviews/" + r.run_id, {
        token,
        ...(write
          ? { decision: choice, reason, binding: data!.binding, revision: data!.history.length }
          : {}),
      });
      if (current.current !== requestId) return;
      if (result.seal !== r.seal || String(result.run_id) !== r.run_id) throw Error("报告已变更，请刷新。");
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
        版本审批 · 原稿与第二稿{["imported", "automatic"].includes(r.source) && " · 查看字段差异与风险"}
      </summary>
      <p>审批依据为本次完整的 V1 → V2 对比，页面筛选不改变范围。仅记录意见，不替换原稿、不触发调用。</p>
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
              项目 #{data.project_id} · 审批人 {data.reviewer} · {data.metrics.comparable} 对，修复{" "}
              {data.metrics.fixed} 次，误伤 {data.metrics.harmed} 次
            </p>
            <div className="grid two">
              {data.versions.map((v, i) => (
                <details key={i}>
                  <summary>
                    {i ? "第二稿" : "原稿"} · {data.skill_sha[i ? "V2" : "V1"].slice(0, 12)}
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
                value={choice}
                onChange={(e) => {
                  choose(e.target.value as Decision);
                  success(false);
                }}
              >
                <option value="">请选择</option>
                {Object.entries(choices).map(([k, v]) => (
                  <option key={k} value={k}>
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
