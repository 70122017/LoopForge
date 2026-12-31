import { useEffect, useState, type FormEvent } from "react";
import { useIdentity, writable } from "../Access";
import { agentLabel, Framework, label, path, request, useQuery } from "../hooks/evaluation";

const api = "/api/evaluations/regressions";
const monitor = "#monitor/regressions";
const planLink = (id: number) => monitor + "?plan=" + id;
type Source = {
  run_id: number;
  baseline_sha: string;
  name: string;
  project_id: number;
  mode: string;
  framework: Framework;
  planned: number;
  schedule_id: number | null;
};
type Timing = { interval_minutes: number; immediate: boolean; first_at?: string };
type Plan = {
  id: number;
  source_run: number;
  project_id: number;
  owner: string;
  mode: string;
  framework: Framework;
  name: string;
  revision: number;
  state: string;
  reason: string | null;
  skipped: number;
  can_manage: boolean;
  next_at: string | null;
  interval_minutes: number;
  latest: { run_id: number; state: string; scheduled_at: string } | null;
};
type Diff = {
  metrics: {
    fixed: number;
    harmed: number;
    comparable: number;
    fixed_fields: number | null;
    harmed_fields: number | null;
  };
  changes: {
    key: { case: string; candidate: string; repeat: number };
    differences: string[];
    gained: string[];
    lost: string[];
    before: boolean;
    after: boolean;
  }[];
};
type History = {
  count: number;
  schedule: Plan;
  entry: {
    state: string;
    run_id: number;
    reason: string | null;
    scheduled_at: string;
    queued_at: string;
    finished_at: string | null;
    comparison: Diff | null;
  } | null;
};
const names: Record<string, string> = {
  active: "已启用",
  paused: "已暂停",
  stopped: "已结束",
  manual: "手动暂停",
  permission_revoked: "创建者权限已撤销",
  baseline_invalid: "基线或运行环境校验失败，请核对原报告并重新建立基线",
  evidence_invalid: "回执不完整或已变化，不能比较",
  invalid: "无法比较",
  running: "执行中",
  completed: "已完成",
  failed: "执行失败",
  queued: "排队中",
  passed: "整题结果",
  fields: "字段",
  extra: "多余字段",
  answer: "答卷",
  route: "Skill 路由",
  execution: "执行与回读",
  events: "工具操作",
  offline_file_check: "离线文件检查",
  delivery: "交付",
  file_sha256: "文件指纹",
  final_reply: "最终回复",
};
const name = (k: string) => names[k] || k;
const time = (value: string) => new Date(value).toLocaleString("zh-CN", { hour12: false });
const period = (minutes: number) =>
  minutes % 1440 === 0
    ? minutes / 1440 + " 天"
    : minutes % 60 === 0
      ? minutes / 60 + " 小时"
      : minutes + " 分钟";
const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
export function RegressionLink({ id }: { id: string }) {
  const { user } = useIdentity();
  const { data } = useQuery<{ project_id: number; regression_id: number | null }>(path(id) + "/progress");
  if (!data) return null;
  if (data.regression_id)
    return (
      <a className="btn" href={planLink(data.regression_id)}>
        查看回归历史
      </a>
    );
  return writable(user, data.project_id) ? (
    <a className="btn" href={monitor + "/" + id}>
      设置定时回归
    </a>
  ) : null;
}

function ClockForm({
  minutes = 1440,
  submit,
  busy,
  edit = false,
}: {
  minutes?: number;
  submit: (data: Timing) => void;
  busy: boolean;
  edit?: boolean;
}) {
  const [when, set] = useState("next");
  const [frequency, choose] = useState(String(minutes));
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const data = new FormData(e.currentTarget);
    const first = data.get("first");
    submit({
      interval_minutes: Number(data.get("minutes") || frequency),
      immediate: when === "now",
      ...(first ? { first_at: new Date(String(first)).toISOString() } : {}),
    });
  }
  return (
    <form className="ev-line ev-space" onSubmit={save}>
      <div className="ev-actions">
        <label>
          回归周期　
          <select
            aria-label="回归周期"
            className="input"
            value={frequency}
            onChange={(e) => choose(e.target.value)}
          >
            {[...new Set([60, 1440, 10080, minutes])].map((n) => (
              <option key={n} value={n}>
                每 {period(n)}
              </option>
            ))}
            <option value="custom">自定义分钟数</option>
          </select>
        </label>
        {frequency === "custom" && (
          <input
            className="input"
            aria-label="间隔分钟数"
            name="minutes"
            type="number"
            min="1"
            max="525600"
            placeholder="间隔分钟数"
            required
          />
        )}
        <label>
          首次执行　
          <select className="input" aria-label="首次执行" value={when} onChange={(e) => set(e.target.value)}>
            <option value="next">一个周期后</option>
            <option value="now">立即首跑</option>
            <option value="pick">指定时间</option>
          </select>
        </label>
        {when === "pick" && (
          <label>
            本地时间（{zone}）<input type="datetime-local" className="input" name="first" required />
          </label>
        )}
      </div>
      <button disabled={busy} className="btn primary">
        {edit ? "保存周期" : "创建回归计划"}
      </button>
    </form>
  );
}

function Delta({ result }: { result: Diff }) {
  const { metrics: m, changes } = result;
  return (
    <div className="ev-space">
      <div className="ev-facts">
        <b>{m.comparable} 个配对题次</b>
        <span className="good">修复 {m.fixed}</span>
        <span className={m.harmed ? "bad" : ""}>误伤 {m.harmed}</span>
        <span>
          字段修复 {m.fixed_fields ?? "未评"} · 受损 {m.harmed_fields ?? "未评"}
        </span>
      </div>
      {!changes.length ? (
        <p>整题、字段和可核对的执行与交付记录均未变化。</p>
      ) : (
        <details open>
          <summary>查看 {changes.length} 个变化题次</summary>
          <div style={{ overflowX: "auto", maxHeight: 360 }}>
            <table>
              <thead>
                <tr>
                  <th>组别 / 题号 / 遍次</th>
                  <th>基线 → 本次</th>
                  <th>变化项</th>
                  <th>修好字段</th>
                  <th>受损字段</th>
                </tr>
              </thead>
              <tbody>
                {changes.map((d, i) => (
                  <tr key={i}>
                    <td>
                      {d.key.candidate} · {d.key.case} · {d.key.repeat}
                    </td>
                    <td>
                      {d.before ? "对" : "错"} → {d.after ? "对" : "错"}
                    </td>
                    <td>{d.differences.map(name).join("、")}</td>
                    <td>{d.gained.join("、") || "—"}</td>
                    <td>{d.lost.join("、") || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}

function HistoryPanel({ plan }: { plan: Plan }) {
  const [offset, set] = useState(0);
  const { data, error, retry } = useQuery<History>(
    api + "/" + plan.id + "/history?offset=" + offset,
    plan.revision,
  );
  const item = data?.entry;
  if (error)
    return (
      <p role="alert">
        {error.message}{" "}
        <button className="btn" onClick={retry}>
          重试
        </button>
      </p>
    );
  if (!data) return <p>正在核验回执…</p>;
  if (!item) return <p>尚未产生回归记录。</p>;
  return (
    <div className="ev-space">
      <div className="ev-line">
        <h3>
          第 {data.count - offset} 次回归 · {name(item.state)}
        </h3>
        <div className="ev-actions">
          <button className="btn" disabled={offset + 1 >= data.count} onClick={() => set(offset + 1)}>
            上一次
          </button>
          <button className="btn" disabled={!offset} onClick={() => set(offset - 1)}>
            下一次
          </button>
          <a className="btn" href={"#report/" + plan.source_run}>
            基线 #{plan.source_run}
          </a>
          <a className="btn" href={(item.state === "completed" ? "#report/" : "#monitor/") + item.run_id}>
            本次运行 #{item.run_id}
          </a>
        </div>
      </div>
      <p className="muted">
        计划 {time(item.scheduled_at)} · 入队 {time(item.queued_at)}
        {item.finished_at && " · 结束 " + time(item.finished_at)}
      </p>
      {item.reason && (
        <p role="alert" className="bad">
          {name(item.reason)}
        </p>
      )}
      {item.comparison && <Delta result={item.comparison} />}
    </div>
  );
}

export default function RegressionSchedules({ run }: { run?: number }) {
  const { user } = useIdentity();
  const [refresh, bump] = useState(0);
  const [project, select] = useState("");
  const [busy, wait] = useState(false),
    [issue, fail] = useState("");
  const [editing, edit] = useState<number>();
  const [open, expand] = useState(Number(new URLSearchParams(location.hash.split("?")[1]).get("plan")) || 0);
  const list = useQuery<Plan[]>(api, refresh);
  const source = useQuery<Source>(run ? api + "/source/" + run : null);
  const runtime = useQuery<{ automatic: boolean }>("/api/evaluations/runtime");
  const data = source.data;
  const projects = [...new Set(list.data?.map((s) => s.project_id))];
  const rows = list.data?.filter((p) => !project || p.project_id === Number(project));
  const update = () => bump((n) => n + 1);
  useEffect(() => {
    const id = setInterval(() => {
      if (!document.hidden) update();
    }, 5000);
    return () => clearInterval(id);
  }, []);
  async function send(url: string, body: object) {
    fail("");
    wait(true);
    try {
      const row = await request<Plan>(url, body);
      edit(undefined);
      expand(row.id);
      select("");
      if (run) location.hash = planLink(row.id);
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
      update();
    }
  }
  function act(row: Plan, action: string, timing?: Timing) {
    if (action === "stop" && !window.confirm("结束后无法恢复，基线与历史记录保留。已入队的任务仍会执行。"))
      return;
    void send(api + "/" + row.id, { revision: row.revision, action, timing });
  }
  return (
    <section className="view active ev">
      <div className="card">
        <div className="ev-line">
          <h2>定时回归</h2>
          <div className="ev-actions">
            <a className="btn" href="#monitor">
              运行监控
            </a>
            <button className="btn" onClick={update}>
              刷新计划
            </button>
          </div>
        </div>
        <p>
          从已完成的离线报告设置计划。每次复用冻结题目、Skill、评分规则与答卷或脚本，逐题对照原始基线。不会发起模型请求。
        </p>
        <small>
          时间按 {zone} 显示，周期按固定分钟计算。
          {runtime.data?.automatic ? "内置 worker 已启用。" : "需保持独立评测 worker 运行。"}{" "}
          暂停或结束只影响未来调度。
        </small>
        {run && (
          <div className="ev-space">
            {source.error ? (
              <p role="alert">{source.error.message}</p>
            ) : !data ? (
              <p>正在检查基线…</p>
            ) : !writable(user, data.project_id) ? (
              <p>仅项目编辑和管理员可创建计划。</p>
            ) : data.schedule_id ? (
              <a href={planLink(data.schedule_id)}>查看已有计划 #{data.schedule_id}</a>
            ) : (
              <>
                <h3>
                  基线 #{run} · {data.name}
                </h3>
                <p>
                  项目 #{data.project_id} · {label(data.mode)} {agentLabel(data.framework)} · 每次 {data.planned} 题次 ·{" "}
                  {data.mode === "imported"
                    ? "重新评分相同答卷，仅检查评分一致性。"
                    : "重跑预设脚本，核对交付与评分。"}{" "}
                  <a href={"#report/" + run}>核对报告</a>
                </p>
                <ClockForm
                  submit={(t) => send(api + "/source/" + run, { baseline_sha: data.baseline_sha, ...t })}
                  busy={busy}
                />
              </>
            )}
          </div>
        )}
        {!!issue && (
          <p className="bad" role="alert">
            {issue}
          </p>
        )}
      </div>
      {list.error && <p role="alert">{list.error.message}</p>}
      {projects.length > 1 && (
        <div className="ev-line ev-space">
          <label>
            筛选项目　
            <select className="input" value={project} onChange={(e) => select(e.target.value)}>
              <option value="">全部授权项目</option>
              {projects.map((p) => (
                <option value={p} key={p}>
                  项目 #{p}
                </option>
              ))}
            </select>
          </label>
        </div>
      )}
      {!rows?.length && !run && list.data && (
        <div className="card">
          <p>暂无定时回归计划。请打开已完成的导入答卷或脚本模拟报告，选择「设置定时回归」。</p>
          <a className="btn" href="#report">
            查看评测报告
          </a>
        </div>
      )}
      {rows?.map((r) => (
        <article className="card" key={r.id}>
          <div className="ev-line">
            <div>
              <small>
                计划 #{r.id} · 项目 #{r.project_id} · {r.owner} · {label(r.mode)} {agentLabel(r.framework)}
              </small>
              <h3>
                {r.name} · {name(r.state)}
              </h3>
            </div>
            <div className="ev-actions">
              <a href={"#report/" + r.source_run} className="btn">
                基线报告 #{r.source_run}
              </a>
              {r.can_manage && r.state !== "stopped" && (
                <>
                  {r.state === "active" && (
                    <button
                      className="btn"
                      disabled={busy}
                      onClick={() => edit(editing === r.id ? undefined : r.id)}
                    >
                      {editing === r.id ? "取消调整" : "调整周期"}
                    </button>
                  )}
                  <button
                    className="btn"
                    disabled={busy}
                    onClick={() => act(r, r.state === "paused" ? "resume" : "pause")}
                  >
                    {r.state === "paused" ? "恢复计划" : "暂停计划"}
                  </button>
                  <button className="btn" disabled={busy} onClick={() => act(r, "stop")}>
                    结束计划
                  </button>
                </>
              )}
              <button className="btn primary" onClick={() => expand(open === r.id ? 0 : r.id)}>
                {open === r.id ? "收起历史" : "回归历史"}
              </button>
            </div>
          </div>
          <p>
            每 {period(r.interval_minutes)}
            {r.next_at && " · 下次 " + time(r.next_at)}
            {r.skipped > 0 && " · 已跳过 " + r.skipped + " 期"}
            {r.reason && " · " + name(r.reason)}
          </p>
          {r.latest && (
            <a href={(r.latest.state === "completed" ? "#report/" : "#monitor/") + r.latest.run_id}>
              最近一次 #{r.latest.run_id} · {name(r.latest.state)}
            </a>
          )}
          {editing === r.id && r.state === "active" && r.can_manage && (
            <ClockForm
              edit
              minutes={r.interval_minutes}
              busy={busy}
              submit={(t) => act(r, "reschedule", t)}
            />
          )}
          {open === r.id && <HistoryPanel plan={r} key={r.latest?.run_id + "-" + r.latest?.state} />}
        </article>
      ))}
    </section>
  );
}
