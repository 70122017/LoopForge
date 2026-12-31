import { ModelResults } from "./Automatic";
import { useEffect, useState } from "react";
import { agentLabel, label, money, path, Progress, request, useQuery } from "../hooks/evaluation";

export default function EvaluationMonitor({
  id,
  initial,
  onProgress,
}: {
  id: number;
  initial: Progress;
  onProgress: (p: Progress) => void;
}) {
  const [progress, set] = useState(initial);
  const [connection, connect] = useState("连接中");
  const [error, warn] = useState(false);
  const logs = useQuery<{ id: number; phase: string; created_at: string | null }[]>(
    "/api/runs/" + id + "/logs",
    progress.event_id,
  );
  useEffect(() => onProgress(progress), [progress, onProgress]);
  const finished = progress.state === "completed" || progress.state === "failed";
  useEffect(() => {
    if (finished) return;
    let active = true;
    const base = path(id);
    const events =
      typeof EventSource === "undefined" ? null : new EventSource(base + "/events?after=" + initial.event_id);
    if (events) {
      events.onopen = () => connect("网页已连接");
      events.onerror = () => connect("轮询中");
    } else connect("轮询中");
    const poll = () =>
      request<Progress>(base + "/progress")
        .then((p) => {
          if (active) {
            warn(false);
            set((prev) => (p.event_id >= prev.event_id ? p : prev));
          }
        })
        .catch(() => {
          if (active) warn(true);
        });
    events?.addEventListener("progress", () => void poll());
    const timer = window.setInterval(poll, 3000);
    return () => {
      active = false;
      events?.close();
      window.clearInterval(timer);
    };
  }, [finished, id, initial.event_id]);
  const stages = [
    "queued",
    "validating",
    ...(progress.workbook ? ["workbooks"] : []),
    ...(progress.text_api || (progress.billing && !progress.paired) ? ["direct"] : []),
    ...(!progress.text_api && (progress.agent_execution || progress.simulation || progress.billing)
      ? progress.paired
        ? ["sandbox_V1", "sandbox_V2"]
        : ["sandbox"]
      : []),
    "scoring",
    "completed",
  ];
  const failed = progress.state === "failed";
  return (
    <div className="card ev">
      {progress.text_api && <ModelResults id={id} />}
      <div className="ev-line">
        <h3>
          {progress.text_api
            ? "自动评测 · " + progress.text_api
            : progress.billing
              ? "DeepSeek 实测"
              : progress.agent_execution ? "Agent 执行与恢复" : progress.workbook ? "工作簿执行" : "离线评测"}{" "}
          · #{id}
        </h3>
        <span className="tag">{finished ? "已结束" : connection}</span>
      </div>
      {progress.agent_execution && (
        <p className="muted">离线脚本驱动沙箱，检查误改、后续恢复和最终交付。无外部模型调用。</p>
      )}
      <div className="ev-progress" role="status">
        <strong className={failed ? "bad" : ""}>{label(progress.stage)}</strong>
        <span>
          已发布 {progress.done} / {progress.planned} 题次
        </span>
      </div>
      <p className="muted">
        {agentLabel(progress.framework) && agentLabel(progress.framework) + " · "}最近进展 ·{" "}
        {progress.last_event_at?.replace("T", " ")}　
        {progress.state === "queued"
          ? "尚未领取 · 已等 " + progress.queued_seconds + " 秒"
          : progress.owner
            ? progress.owner + " 已领取 · 当前阶段 " + progress.elapsed_in_stage + " 秒"
            : "任务已结束"}
      </p>
      {progress.billing && (
        <p>
          已登记 {progress.billing.requests} 次请求 · 输入 {progress.billing.input} / 输出{" "}
          {progress.billing.output} Token ·{" "}
          {progress.billing.micro_cny == null
            ? "费用未知"
            : "估算含预留 ¥" + (progress.billing.micro_cny / 1e6).toFixed(6)}{" "}
          · 待结算 {progress.billing.pending} 次
          {progress.max_micro_cny != null && <> · 整批金额上限 {money(progress.max_micro_cny)}</>}
        </p>
      )}
      {!failed && (
        <ol className="ev-steps">
          {stages.map((s, i) => (
            <li key={s} className={i <= stages.indexOf(progress.stage) ? "current" : ""}>
              {label(s)}
            </li>
          ))}
        </ol>
      )}
      {logs.data && (
        <details>
          <summary>阶段记录 · {logs.data.length} 条</summary>
          {logs.data.map((l) => (
            <p className="muted" key={l.id}>
              #{l.id}　{l.created_at?.replace("T", " ").slice(0, 19)}　{label(l.phase)}
            </p>
          ))}
        </details>
      )}
      {logs.error && (
        <button className="ev-link" onClick={logs.retry}>
          重新读取阶段记录
        </button>
      )}
      {error && (
        <p role="alert" className="bad">
          连接中断，保留上次进度，正在自动重试。
        </p>
      )}
      {!finished && (
        <p className="muted">全部题次校验通过后一次性发布成绩。可以关闭此页，稍后按运行编号继续查看。</p>
      )}
      {progress.state === "queued" && progress.automatic && (
        <p>等待内置评测服务自动领取，无须另开终端。可以按运行编号找回。</p>
      )}
      {progress.state === "queued" && !progress.automatic && (
        <p>
          等待独立 worker 领取。页面连接正常不代表任务已经开始。若持续排队，请联系平台维护人员，提供运行编号 #
          {id}。无需重复提交。
          <br />
          维护人员可在项目目录用同一数据库启动 <code>.venv/bin/python -m apps.worker.evaluations</code>。
        </p>
      )}
      {failed && (
        <p role="alert" className="bad">
          本次未发布成绩。
          {failureHints[progress.reason ?? ""] ??
            (progress.workbook
              ? progress.reason === "sandbox_timeout"
                ? "工作簿执行超时。请联系维护人员检查后台执行进程。"
                : "请联系维护人员核对工作簿缓存、执行环境和交付记录。"
              : progress.agent_execution
                ? "请核对五份任务文件、OpenCode 沙箱和执行回执。证据不完整时不会发布成绩。"
              : progress.reason?.startsWith("sandbox")
                ? "请检查本机沙箱、所选 Agent 的安装版本和回环端口权限。"
                : progress.billing
                  ? "请核对预算和网关状态。已预留费用不会自动释放，任务不会自动补跑。"
                  : "请核对已冻结的任务包和答卷。")}{" "}
          <code>{progress.reason}</code>
        </p>
      )}
      {progress.state === "completed" && (
        <div className="ev-actions">
          <a className="btn primary" href={"#report/" + id}>
            查看评测报告 →
          </a>
          {!progress.agent_execution && !progress.workbook && progress.variant_count !== 1 && (
            <a className="btn" href={"#candidates/" + id}>
              比较各组
            </a>
          )}
        </div>
      )}
      {failed && <a href={progress.agent_execution ? "#create/pack/agent_execution" : progress.workbook ? "#create/workbook" : progress.text_api ? "#dashboard" : "#create/pack"}>重新配置评测 →</a>}
    </div>
  );
}

const failureHints: Record<string, string> = {
  credential_unavailable: "个人凭据已删除、过期或当前后台无法解密。请核对模型配置和密钥库。",
  provider_failed: "模型请求失败或返回格式不兼容。请核对地址、密钥、模型名和输出参数。不会自动重试。",
  output_truncated: "模型回答被截断，未参与评分。请检查输出长度上限和已记录的用量。",
  output_filtered: "模型服务过滤了回答，未参与评分。请检查输入和已记录的用量。",
  summary_mismatch: "报告汇总与逐题记录不一致。请把运行编号交给维护人员核查，无需重复提交。",
};
