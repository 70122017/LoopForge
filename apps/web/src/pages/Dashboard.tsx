import { useState } from "react";
import { writable, useIdentity } from "../Access";
import type { RecentRun } from "../hooks/useApi";
import { phaseName, useRuns } from "../components/RunPicker";
import { archives, arm, Entry, Evaluation, label, money, path, useQuery } from "../hooks/evaluation";
import { TaskArt } from "../components/TaskArt";

const entries = [
  ["prompt", "Prompt 评测", "输入提示词，检查模型回答是否符合要求", "prompt"],
  ["skill", "Skill 评测", "上传技能说明，验证规则或比较两个版本", "skill"],
  ["agent", "Agent 评测", "检查技能加载、工具误操作、纠错和交付", "pack"],
] as const;

function ExampleRow({ entry }: { entry: Entry }) {
  const id = entry.run_id;
  const state = useQuery<Evaluation>(path(id));
  const report = state.data;
  const stats = report?.variants.map((v) => ({ name: arm(v), ...report.overall[v].business })) ?? [];
  const best = stats.reduce<(typeof stats)[number] | undefined>(
    (top, s) => (!top || s.accuracy > top.accuracy ? s : top),
    undefined,
  );
  const pct = best ? (best.accuracy * 100).toFixed(1) + "%" : "—";
  return (
    <tr>
      <td>
        <a className="record-name" href={"#report/" + id}>
          {label(id)}
        </a>
      </td>
      <td>{entry.planned}</td>
      <td>
        {state.error ? (
          <button className="ev-link" onClick={state.retry}>
            重新读取
          </button>
        ) : best ? (
          <div
            className="high-score"
            title={stats.map((s) => s.name + " " + s.passed + "/" + s.valid).join(" · ")}
          >
            <span className="ev-track">
              <i style={{ width: pct }} />
            </span>
            <b>{pct}</b>
            <small>
              {best.passed}/{best.valid}
            </small>
          </div>
        ) : (
          "…"
        )}
      </td>
      <td title={money(report?.totals?.micro_cny)}>
        {report?.totals?.micro_cny != null
          ? "¥" + (report.totals.micro_cny / 1e6).toFixed(2)
          : report && !report.totals
            ? "离线"
            : "—"}
      </td>
      <td>
        <a href={"#report/" + id}>
          查看报告 <span aria-hidden>→</span>
        </a>
      </td>
    </tr>
  );
}

export function Examples() {
  const history = useQuery<Entry[]>(archives);
  if (history.error)
    return (
      <button className="btn" onClick={history.retry}>
        重新加载示例
      </button>
    );
  if (!history.data) return <p className="muted">正在读取示例…</p>;
  return (
    <div className="records-table">
      <table>
        <thead>
          <tr>
            <th>示例名称</th>
            <th>评测题次</th>
            <th>单组最高正确率</th>
            <th>估算费用</th>
            <th aria-label="操作" />
          </tr>
        </thead>
        <tbody>
          {history.data.map((e) => (
            <ExampleRow key={e.run_id} entry={e} />
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Tasks({ runs }: { runs: RecentRun[] }) {
  const [limit, more] = useState(8);
  if (!runs.length) return <p className="no-runs">还没有评测任务。完成首次评测后，结果会出现在这里。</p>;
  return (
    <div className="records-table">
      <table>
        <thead>
          <tr>
            <th>任务名称</th>
            <th>编号</th>
            <th>状态</th>
            <th>创建时间</th>
            <th aria-label="操作" />
          </tr>
        </thead>
        <tbody>
          {runs.slice(0, limit).map((r) => {
            const route = (r.has_report ? "#report/" : "#monitor/") + r.id;
            return (
              <tr key={r.id}>
                <td>
                  <a href={route} className="record-name">
                    {r.task_name || r.run_label || "任务 " + r.id}
                  </a>
                </td>
                <td>#{r.id}</td>
                <td>
                  <span className="run-state" data-state={r.phase}>
                    {phaseName(r)}
                  </span>
                </td>
                <td>{r.created_at?.slice(0, 16).replace("T", " ") || "—"}</td>
                <td>
                  <a href={route}>{r.has_report ? "查看报告" : "查看进度"} →</a>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {runs.length > limit && (
        <button className="ev-link" onClick={() => more(limit + 8)}>
          查看更多
        </button>
      )}
    </div>
  );
}

export default function Dashboard({ tasksOnly = false }: { tasksOnly?: boolean }) {
  const { user } = useIdentity();
  const can = writable(user);
  const { runs, error } = useRuns();
  return (
    <section className="home-view">
      {can && !tasksOnly && (
        <>
          <h1 className="page-title">你想评测什么？</h1>
          <p className="entry-intro">
            有指令和案例就能让模型作答，先预览费用再决定。已有两版答卷可直接离线复核。
          </p>
          <div className="launchers">
            {entries.map(([type, title, hint, route]) => (
              <a className={"launcher entry-" + type} key={type} href={"#create/" + route}>
                <TaskArt type={type} />
                <span>
                  <strong>{title}</strong>
                  <small>{hint}</small>
                </span>
                <svg
                  width="18"
                  height="18"
                  fill="none"
                  viewBox="0 0 20 20"
                  stroke="currentColor"
                  strokeWidth="1.6"
                  aria-hidden="true"
                >
                  <path d="M4 16 16 4 M5 4h11v11" />
                </svg>
              </a>
            ))}
          </div>
        </>
      )}
      <div className="records-head">
        {!tasksOnly && <h2>最近任务</h2>}
        {can && <a href="#create/workbook">工作簿执行</a>}
        {can && <a href="#create/review">已有两版答卷？离线复核</a>}
        <a href="#examples">查看使用示例 →</a>
      </div>
      {error ? (
        <p className="form-error">{error}</p>
      ) : runs ? (
        <Tasks runs={runs} />
      ) : (
        <p className="muted">正在读取任务…</p>
      )}
    </section>
  );
}
