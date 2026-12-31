import { useState } from "react";
import { agentLabel, arm, label, path, type AgentTrial, type Evaluation } from "../hooks/evaluation";
import { Inspector } from "./EvaluationEvidence";

const trajectory = {
  clean: "始终正确", recovered: "从错改对", restored: "中途出错后恢复",
  regressed: "由对改错", relapsed: "修好后复发", unresolved: "始终错误", no_file: "无文件",
};
const ratio = (n: number, total: number) => total ? n + "/" + total : "未测";
const protectedState = (p: AgentTrial["protected"]) =>
  !p.assessed ? "未测" : p.remaining.length ? "仍有误改" : p.violated.length ? "误改后恢复" : "无误改";

export function AgentWrites({ row }: { row: AgentTrial }) {
  const { execution: e, workspace, protected: p } = row;
  return <>
    <p>官方{row.reward.overall === 1 ? "通过" : "未通过"} · 输入{row.reward.input_preserved ? "已保留" : "未保留"}</p>
    <h4>逐次写入 · {trajectory[row.status]}</h4>
    {row.writes.map((write, index) => (
      <div className="agent-write" key={index}>
        <b className={write.passed ? "good" : "bad"}>第 {index + 1} 次 · {write.passed ? "文件正确" : "文件错误"}</b>
        {write.fixed.length > 0 && <span>修复 {write.fixed.join("、")}</span>}
        {write.lost.length > 0 && <span className="bad">丢失 {write.lost.join("、")}</span>}
        {write.protected_errors.length > 0 && <span className="bad">误改 {write.protected_errors.join("、")}</span>}
        {write.extra.length > 0 && <span>多余 {write.extra.join("、")}</span>}
        <small>{Object.entries(write.fields).map(([name, value]) => name + " · " + label(value)).join("，")}</small>
      </div>
    ))}
    <p>保护字段 · {protectedState(p)}
      {p.restored.length > 0 && "，已恢复 " + p.restored.join("、")}
      {p.remaining.length > 0 && "，未恢复 " + p.remaining.join("、")}
    </p>
    <p>工具失败 {e.failed_actions} 次，后续同操作恢复 {ratio(e.recovered, e.recovery_opportunities)}。</p>
    <details open={workspace.unexpected_change || row.input_verifier_disagreement}>
      <summary>工作区 · 初态{workspace.reset_verified ? "已核验" : "未核验"} · {workspace.unexpected_change ? "有额外变动" : "无额外变动"}</summary>
      {row.input_verifier_disagreement && <p className="bad">输入文件核验与评分记录有分歧。</p>}
      <p>输入文件{workspace.input_changed ? "有变动" : "未变"} · Skill 文件{workspace.skill_changed ? "存在状态改变" : "存在状态未变"}
        {workspace.skills_dir_removed && " · Skill 目录移除"} · Git 记录{workspace.git_changed ? "有变动" : "未变"}</p>
      <p>额外文件 {workspace.extra_files} · 额外目录 {workspace.extra_dirs} · 符号链接 {workspace.symlinks} · 特殊文件 {workspace.special_files}</p>
    </details>
  </>;
}

function EvidenceTable({ id, rows }: { id: string; rows: AgentTrial[] }) {
  const [selected, select] = useState<AgentTrial>();
  const [group, setGroup] = useState("");
  const [issue, setIssue] = useState("");
  const filters: Record<string, (row: AgentTrial) => boolean> = {
    "发生误改": r => !!r.protected.violated.length,
    "仍有误改": r => !!r.protected.remaining.length,
    "工具失败": r => !!r.execution.failed_actions,
    "由对改错或复发": r => r.status === "regressed" || r.status === "relapsed",
    "漏加载或误加载": r => r.routing?.outcome === "missed" || r.routing?.outcome === "false_trigger",
    "一致但文件错误": r => r.delivery.status === "full_match" && !r.file_correct,
    "回复冲突": r => r.delivery.status === "conflict",
    "无文件": r => r.status === "no_file",
    "工作区额外变动": r => r.workspace.unexpected_change,
  };
  const shown = rows.filter(r => (!group || group === r.key.candidate) && (!issue || filters[issue](r)));
  return (
    <section className="card">
      <div className="ev-line">
        <h3>逐次执行 <small>· {shown.length} 题次</small></h3>
        <div className="ev-actions">
          <select aria-label="筛选组别" className="input" value={group} onChange={e => setGroup(e.target.value)}>
            <option value="">全部组别</option>
            <option value="C">{arm("C")}</option>
            <option value="D">{arm("D")}</option>
          </select>
          <select aria-label="筛选执行情况" className="input" value={issue} onChange={e => setIssue(e.target.value)}>
            <option value="">全部情况</option>
            {Object.keys(filters).map(name => <option key={name}>{name}</option>)}
          </select>
        </div>
      </div>
      <p className="muted">打开证据可查每次写入、工具记录和最终回复，也可选择同题同遍的另一组并排核对。</p>
      <div className="ev-scroll">
        <table aria-label="逐次执行" className="agent-trials">
          <thead><tr>
            <th>题号 · 遍次</th><th>组别 · 加载</th><th>文件变化</th><th>保护字段</th>
            <th>工具失败</th><th>回复与文件</th><th>官方评分</th><th>证据</th>
          </tr></thead>
          <tbody>{shown.map(r => (
            <tr key={r.trial_id} data-case={r.key.case} data-variant={r.key.candidate} data-repeat={r.key.repeat}>
              <td>{r.key.case} · 第 {r.key.repeat} 遍</td>
              <td>{r.key.candidate} · {r.routing ? label(r.routing.outcome) : "无 Skill"}</td>
              <td className={r.file_correct ? "" : "bad"}>{trajectory[r.status]}</td>
              <td className={r.protected.remaining.length ? "bad" : ""}>{protectedState(r.protected)}</td>
              <td>{r.execution.failed_actions || "—"}</td>
              <td className={r.delivery.status === "conflict" ? "bad" : ""}>
                {r.delivery.status === "full_match" && !r.file_correct ? "一致但文件错误" : label(r.delivery.status)}
              </td>
              <td>{r.reward.overall === 1 ? <span className="good">通过</span> : <span className="bad">未通过</span>}</td>
              <td><button className="ev-link" onClick={() => select(r)}>查看证据</button></td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      {!shown.length && <p className="muted">该条件下没有执行记录。</p>}
      {selected && <Inspector id={id} ids={[selected.trial_id]} source={selected} close={() => select(undefined)}
        supplement={trialId => {
          const row = rows.find(r => r.trial_id === trialId);
          return row && <AgentWrites row={row} />;
        }} />}
    </section>
  );
}

export default function AgentExecutionReport({ report }: { report: Evaluation }) {
  const a = report.assessments.agent_execution;
  if (!a || report.source !== "simulation" || a.protocol !== "agent-execution.v1" || a.transport !== "scripted_loopback" ||
    !a.rows?.length || a.rows.length !== report.valid || a.outcomes?.trials !== report.valid ||
    a.official?.scored_attempts !== report.valid || new Set(a.rows.map(r => r.trial_id)).size !== report.valid ||
    a.rows.some(r => !r.trial_id || !r.protected || !r.workspace || !r.execution || !r.delivery ||
      !r.writes || !r.reward || (r.status === "no_file") !== (r.delivery.status === "missing_file") ||
      (r.status === "no_file" && (r.reward.overall || r.file_correct || r.writes.length))) ||
    !a.arms?.D?.routing || [a.arms.C, a.arms.D].some(group =>
      !group?.execution || !group.delivery || !group.by_trigger?.should_load || !group.by_trigger.should_not_load))
    return <p role="alert">Agent 执行证据不完整或协议不匹配，暂时无法展示。</p>;

  const { outcomes: o, arms, rows } = a;
  const { write_outcomes: w, reply_vs_file: reply } = o;
  const route = a.arms.D.routing;
  return <div className="ev agent-report">
    <div className="card ev-banner">
      <div className="ev-line">
        <div>
          <small>{agentLabel(report.framework)} · {a.independent_tasks} 道独立题 · {a.families} 个题族 · 各组每题 {report.repeats} 遍 · {o.trials} 题次</small>
          <h2>Agent 执行与交付 · {report.task_name || label(report.businesses[0])}
            {/^\d+$/.test(report.run_id) && " · #" + report.run_id}</h2>
        </div>
        <a className="btn" download href={path(report.run_id) + "/export"}>导出评测记录 · JSON</a>
      </div>
      <div className="ev-facts">
        <b>官方通过 {ratio(o.official_passes, o.trials)}</b>
        <span>工具动作 {arms.C.execution.actions + arms.D.execution.actions} 次</span>
        <span>写入 {arms.C.execution.writes + arms.D.execution.writes} 次</span>
        <span>无文件 {w.no_file ?? 0}</span>
      </div>
      <p>官方通过要求文件正确且原始输入保留。预设脚本驱动真实工具，加载、错误和修复动作由脚本指定，不能据此判断 Skill 提升、自主纠错能力或线上成本。</p>
      <small>本地脚本响应 {a.local_gateway_calls} 次 · 外部调用 {report.offline.external_calls} 次 · 离线费用 ¥0</small>
    </div>

    <section className="card">
      <h3>误操作与恢复</h3>
      <div className="ev-options">
        <div><b>保护字段</b>误改 {ratio(o.protected_incidents, o.protected_checked)}<br/>
          完全恢复 {ratio(o.protected_restored, o.protected_incidents)}<br/>仍有误改 {o.protected_unresolved}</div>
        <div><b>业务纠正 {ratio(w.recovered ?? 0, o.initially_wrong)}</b>
          由对改错 {w.regressed ?? 0}<br/>修好后复发 {w.relapsed ?? 0}</div>
        <div><b>工具失败 {o.tool_failures} 次</b>
          同操作恢复 {ratio(o.tool_recovered, o.tool_recovery_opportunities)}</div>
        <div><b>工作区</b>初态核验 {ratio(o.reset_verified, o.trials)}<br/>额外变动 {o.workspace_changes} 题次</div>
      </div>
      <p>业务纠正只看首次写错后最终交对的题次。工具恢复只看失败后相同操作是否成功。没有可核对的机会时标为未测。</p>
      <p>回复一致 {reply.full_match ?? 0} 次，其中一致但文件错误 {arms.C.delivery.consistent_but_incorrect + arms.D.delivery.consistent_but_incorrect} 次。
        回复冲突 {reply.conflict ?? 0} 次。回复不能替代文件。</p>
      <small>保护字段按发生过误改的题次统计。工作区只对比初末清单，无法排除中途的短暂变动。这些检查不改变官方分数。</small>
    </section>

    <section className="card">
      <h3>按 Skill 触发条件对照</h3>
      <p>C 组没有可调用的 Skill，不计漏加载。D 组应触发时已加载 {route.loaded} 次，漏加载 {route.missed} 次。
        不应触发时正确跳过 {route.not_triggered} 次，误加载 {route.false_trigger} 次。</p>
      <div className="ev-scroll">
        <table aria-label="按触发条件对照">
          <thead><tr>
            <th>组别 · 官方通过</th><th>条件</th><th>官方通过</th><th>误改 / 已查</th>
            <th>误改恢复</th><th>业务纠正</th><th>同操作恢复</th><th>无文件</th>
          </tr></thead>
          {(["C", "D"] as const).map(group => {
            const { should_load: on, should_not_load: off } = arms[group].by_trigger;
            return <tbody key={group}>{[on, off].map((s, j) => <tr key={j}>
              {j === 0 && <th scope="rowgroup" rowSpan={2}>{arm(group)} · {ratio(on.official_passes + off.official_passes, on.trials + off.trials)}</th>}
              <td>{j ? "不应触发" : "应触发"}</td>
              <td>{ratio(s.official_passes, s.trials)}</td>
              <td>{ratio(s.protected_incidents, s.protected_checked)}</td>
              <td>{ratio(s.protected_restored, s.protected_incidents)}</td>
              <td>{ratio(s.write_outcomes.recovered ?? 0, s.initially_wrong)}</td>
              <td>{ratio(s.tool_recovered, s.tool_recovery_opportunities)}</td>
              <td>{s.trials ? s.write_outcomes.no_file ?? 0 : "未测"}</td>
            </tr>)}</tbody>;
          })}
        </table>
      </div>
    </section>
    <EvidenceTable id={report.run_id} rows={rows} />
  </div>;
}
