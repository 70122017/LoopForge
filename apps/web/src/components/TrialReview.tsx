import { useRef, useState } from "react";
import { useIdentity } from "../Access";
import { arm, format, request, type Evaluation } from "../hooks/evaluation";

type Item = {
  trial_id: string;
  subject_sha: string;
  prompt: string;
  input: Record<string, unknown>;
  reference: unknown;
  answer: string;
  passed: boolean;
  summary: { covered: number; disagreements: number | null };
  options: { id: string; case: string; repeat: number; variant: string; reviews: number }[];
  ratings: { reviewer: string; rubric: string; is_correct: boolean; reasoning: string }[];
};
export default function TrialReview({ report }: { report: Evaluation }) {
  const { user } = useIdentity();
  const [data, show] = useState<Item>();
  const [id, pick] = useState("");
  const [token, enter] = useState("");
  const [rubric, criterion] = useState("");
  const [reason, explain] = useState("");
  const [verdict, choose] = useState("");
  const [error, fail] = useState("");
  const [busy, wait] = useState(false);
  const serial = useRef(0);
  const needsToken = user.approval_token_required;
  async function submit(write: boolean) {
    const current = ++serial.current;
    wait(true);
    fail("");
    try {
      const r = await request<Item>("/api/evaluations/assessments/" + report.run_id, {
        token,
        trial_id: id || undefined,
        verdict:
          write && data
            ? {
                subject_sha: data.subject_sha,
                rubric: rubric.trim(),
                reason: reason.trim(),
                passed: verdict === "yes",
              }
            : undefined,
      });
      if (serial.current !== current) return;
      show(r);
      pick(r.trial_id);
      explain("");
      choose("");
    } catch (e) {
      if (serial.current === current) fail((e as Error).message);
    } finally {
      if (serial.current === current) {
        enter("");
        wait(false);
      }
    }
  }
  const loaded = data?.trial_id === id;
  return (
    <details
      className="card trial-review"
      onToggle={(e) => {
        if (!e.currentTarget.open) {
          serial.current++;
          wait(false);
          enter("");
          show(undefined);
          pick("");
          choose("");
          explain("");
          fail("");
        }
      }}
    >
      <summary>逐条人工复核 · 查看参考答案与记录意见</summary>
      <p>
        可按事实准确、引用可靠等标准独立判断。每人对同一条回答的每项标准只能提交一次，确认后保留记录，不改变自动成绩。评语单独保存。
      </p>
      <fieldset disabled={busy}>
        <div className="ev-line">
          {data && (
            <select
              className="input"
              aria-label="选择复核回答"
              value={id}
              onChange={(e) => {
                pick(e.target.value);
                explain("");
                choose("");
                fail("");
              }}
            >
              {data.options.map((v) => (
                <option value={v.id} key={v.id}>
                  {v.case} · 第 {v.repeat} 遍 · {arm(v.variant)}
                  {v.reviews ? " · " + v.reviews + " 条意见" : ""}
                </option>
              ))}
            </select>
          )}
          {needsToken && (
            <input
              aria-label="复核口令"
              type="password"
              className="input"
              autoComplete="off"
              value={token}
              onChange={(e) => enter(e.target.value)}
              placeholder="每次操作需输入审批口令"
            />
          )}
          <button className="btn" disabled={needsToken && !token} onClick={() => submit(false)}>
            读取复核材料
          </button>
        </div>
        {data && loaded && (
          <>
            <p role="status">
              已复核 {data.summary.covered} / {report.valid} 条 · 与自动结果不同的意见{" "}
              {data.summary.disagreements ?? 0} 条
            </p>
            <div className="grid two">
              <div>
                <h4>案例与参考标准</h4>
                <p>{data.prompt}</p>
                {!!Object.keys(data.input).length && <pre>{format(data.input)}</pre>}
                <pre>{format(data.reference)}</pre>
              </div>
              <div>
                <h4>原始回答 · 自动{data.passed ? "通过" : "未通过"}</h4>
                <pre>{data.answer || "（空回答）"}</pre>
              </div>
            </div>
            {data.ratings.map((v) => (
              <p key={JSON.stringify([v.reviewer, v.rubric])}>
                <b>
                  {v.reviewer} · {v.rubric} · {v.is_correct ? "通过" : "未通过"}
                </b>
                　{v.reasoning}
              </p>
            ))}
            <div className="grid two">
              <label>
                复核标准
                <input
                  className="input"
                  placeholder="例如：所有数字可从原文核实"
                  maxLength={500}
                  value={rubric}
                  onChange={(e) => criterion(e.target.value)}
                />
              </label>
              <label>
                人工判断
                <select className="input" value={verdict} onChange={(e) => choose(e.target.value)}>
                  <option value="">请选择</option>
                  <option value="yes">通过</option>
                  <option value="no">未通过</option>
                </select>
              </label>
            </div>
            <label>
              判断依据
              <textarea
                className="textarea"
                maxLength={2000}
                value={reason}
                onChange={(e) => explain(e.target.value)}
              />
            </label>
            <button
              className="btn"
              disabled={!verdict || !rubric.trim() || !reason.trim() || (needsToken && !token)}
              onClick={() => submit(true)}
            >
              提交独立意见
            </button>
          </>
        )}
        {error && (
          <p role="alert" className="form-error">
            {error}
          </p>
        )}
      </fieldset>
    </details>
  );
}
