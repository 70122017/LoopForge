import { grading, type Grader } from "./TestCases";
import { RegressionLink } from "./RegressionSchedules";
import { ModelResults } from "./Automatic";
import WorkbookReport from "./WorkbookReport";
import AgentExecutionReport from "./AgentExecutionReport";
import EvaluationApproval from "./EvaluationApproval";
import EvaluationIteration from "./EvaluationIteration";
import { choices, params, link, useScope } from "../hooks/reportScope";
import { useState, useSyncExternalStore } from "react";
import {
  agentLabel,
  arm,
  Dimensions,
  Evaluation,
  format,
  label,
  money,
  Pair,
  path,
  query,
  useQuery,
} from "../hooks/evaluation";
import { Badge, Inspector, Options, Status, TrialTable } from "./EvaluationEvidence";

type Selection = Record<string, string>;
type Jump = (filter: Selection) => void;
const percent = (n: number) => (100 * n).toFixed(1) + "%";
const tabs = ["业务质量", "Skill 路由", "Agent 执行", "交付一致性", "成本与时延"];
function rows(group: Dimensions, repeats: number, jump: Jump) {
  const { business: b, routing: r, execution: e, delivery: d, cost: c } = group;
  const link = (n: number, filter: Selection) => (
    <button className="ev-link" disabled={!n} onClick={() => jump(filter)}>
      {n}
    </button>
  );
  const file = (status: string) => link(d?.status[status] || 0, { delivery: status });
  return [
    {
      正确题次: b.passed + " / " + b.valid,
      错误题次: link(b.valid - b.passed, { passed: "false" }),
      正确字段: b.fields ? b.correct_fields + " / " + b.fields : "—",
      多余字段: b.extra_fields,
      各遍全对: repeats > 1 ? b.all_repeats_correct + " / " + b.complete_cases : "—",
      各遍有波动: b.mixed,
      执行内修复: group.within_fixed,
      执行内误伤: group.within_harmed,
      执行内受损字段: group.within_harmed_fields,
    },
    {
      可观察题次: r?.observed,
      尝试调用题次: r?.attempted_trials,
      核验加载次数: r?.verified_loads,
      正确加载: r && link(r.loaded, { route: "loaded" }),
      漏加载: r && link(r.missed, { route: "missed" }),
      误加载: r && link(r.false_trigger, { route: "false_trigger" }),
      正确跳过: r && link(r.not_triggered, { route: "not_triggered" }),
      应加载且加载后答对: r?.positive_pass_after_load,
    },
    {
      文件题次: e?.observed,
      成功操作: e && e.allowed_successes + " / " + e.actions,
      失败操作: e?.failed_actions,
      越界操作: e?.out_of_scope,
      拦截: e?.blocked,
      先读后写: e?.read_before_write,
      输入未变: e?.input_preserved,
      回读一致: e && (e.readback.verified || 0),
    },
    {
      可检查文件: d?.observed,
      完整一致: d && file("full_match"),
      部分吻合: d && file("partial_match"),
      冲突: d && file("conflict"),
      含糊: d && file("ambiguous"),
      未声明: d && file("no_claim"),
      无效文件: d && file("invalid_file"),
      一致但答错: d?.consistent_but_incorrect,
    },
    {
      请求次数: c?.calls,
      "输入 Token": c?.input.toLocaleString(),
      "输出 Token": c?.output.toLocaleString(),
      估算费用: money(c?.micro_cny),
      每次正确交付: money(c?.micro_cny_per_success),
      平均时延: c && c.mean_seconds.toFixed(2) + " s",
      "P95 时延": c && c.p95_seconds.toFixed(2) + " s",
      时延范围: c && (c.latency_scope === "model_request" ? "模型请求" : "沙箱任务"),
    },
  ] as Record<string, React.ReactNode>[];
}

function Headline({ report: r }: { report: Evaluation }) {
  const { before, after } = choices(r);
  const single = r.variants.length === 1;
  const pairs = useQuery<Pair[]>(single ? null : path(r.run_id) + "/comparisons" + query({ before, after }));
  const stats = r.overall[after].business,
    old = r.overall[before].business;
  const result = pairs.data?.[0]?.metrics;
  const name =
    r.grader && Object.prototype.hasOwnProperty.call(grading, r.grader) ? grading[r.grader as Grader] : "";
  const missed = stats.valid - stats.passed;
  const direction = query({ before, after, flag: "harm" });
  return (
    <div className="report-headline">
      <strong>
        {single ? "全部案例" : arm(before) + " → " + arm(after)}　
        <span>
          {single ? "" : old.passed + " / " + old.valid + " → "}
          {stats.passed} / {stats.valid} 通过
        </span>
      </strong>
      {result && (
        <p>
          原来出错、这次通过 {result.fixed} 次，原来通过、这次出错 {result.harmed} 次。
          {result.harmed > 0 && <a href={"#candidates/" + r.run_id + direction}>查看新增错误 →</a>}
        </p>
      )}
      {pairs.error && (
        <p>
          配对结果暂时无法读取。
          <button className="ev-link" onClick={pairs.retry}>
            重试
          </button>
        </p>
      )}
      {single && (
        <p>
          {missed
            ? "还有 " + missed + " 次未通过，点击下方错误次数查看原始回答。"
            : "本批案例全部通过，可补充边界案例再测。"}
        </p>
      )}
      {name && (
        <small>
          判定标准 · {name}
          {r.grader === "numeric" ? " ± " + r.abs_tol : ""}
          {r.grader === "rules" ? "。规则通过仅表示满足指定条件，事实和表达质量还需人工判断。" : ""}
        </small>
      )}
    </div>
  );
}

function Overview({ report: r }: { report: Evaluation }) {
  const [tab, choose] = useState(Number(params().get("tab")) || 0);
  const preset = choices(r);
  const [scope, setScope] = useState(
    params().get("scope") ||
      (preset.business ? "business/" + preset.business : preset.skill ? "skill_arm/" + preset.skill : ""),
  );
  const [edited, editScope] = useState(false);
  useScope("report", r.run_id, {
    scope,
    tab,
    ...(edited
      ? {
          business: scope.startsWith("business/") ? scope.slice(9) : "",
          skill_arm: scope.startsWith("skill_arm/") ? scope.slice(10) : "",
          ...(scope.startsWith("skill_arm/") && preset.policy
            ? { policy: "", before: "", after: "", flag: "" }
            : {}),
        }
      : {}),
  });

  const [target, jump] = useState<{ filters: Selection; rev: number }>({ filters: {}, rev: 0 });
  const [kind, key] = scope.split("/");
  const groups =
    kind === "business"
      ? r.by_business[key]
      : kind === "skill_arm"
        ? r.by_skill[key]
        : kind === "positive"
          ? r.by_scope[key]
          : r.overall;
  const filter: Selection = scope ? { [kind]: kind === "positive" ? String(key === "in_scope") : key } : {};
  function focus(filters: Selection) {
    jump((t) => ({ filters: { ...filter, ...filters }, rev: t.rev + 1 }));
    document.getElementById("trial-table")?.scrollIntoView({ block: "start" });
  }
  const metrics = r.variants.map((v) => rows(groups[v], r.repeats, (f) => focus({ ...f, variant: v }))[tab]);
  return (
    <>
      <div className="card">
        <div className="ev-line">
          <h3>分组表现</h3>
          <select
            className="input"
            aria-label="汇总范围"
            value={scope}
            onChange={(e) => {
              setScope(e.target.value);
              editScope(true);
              const [k, v] = e.target.value.split("/");
              jump((t) => ({
                rev: t.rev + 1,
                filters: k ? { [k]: k === "positive" ? String(v === "in_scope") : v } : {},
              }));
            }}
          >
            <option value="">全部业务与条件</option>
            {r.businesses.map((n) => (
              <option key={n} value={"business/" + n}>
                {label(n)}
              </option>
            ))}
            {r.skill_arms.map((n) => (
              <option key={n} value={"skill_arm/" + n}>
                {arm(n)}
              </option>
            ))}
            {Object.keys(r.by_scope).map((n) => (
              <option key={n} value={"positive/" + n}>
                {n === "in_scope" ? "应触发" : "无需触发"}
              </option>
            ))}
          </select>
        </div>
        <div className="ev-bars">
          {r.variants.map((v, i) => {
            const b = groups[v].business;
            return (
              <button key={v} onClick={() => focus({ variant: v })}>
                <span>{arm(v)}</span>
                <span className="ev-track">
                  <i
                    style={{
                      width: percent(b.accuracy),
                      background: ["var(--blue)", "var(--purple)", "var(--cyan)", "var(--green)"][i],
                    }}
                  />
                </span>
                <b>{percent(b.accuracy)}</b>
                <small>
                  {b.passed} / {b.valid}
                </small>
              </button>
            );
          })}
        </div>
        <div className="ev-switch">
          {tabs.map((name, i) =>
            r.source === "automatic" && i > 0 && i < 4 ? null : (
              <button key={name} aria-pressed={tab === i} onClick={() => choose(i)}>
                {name}
              </button>
            ),
          )}
        </div>
        <div className="ev-scroll ev-metrics">
          <table>
            <thead>
              <tr>
                <th>指标</th>
                {r.variants.map((k) => (
                  <th key={k}>{arm(k)}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {Object.keys(metrics[0])
                .filter((k) => metrics.some((m) => m[k] !== undefined))
                .map((k) => (
                  <tr key={k}>
                    <td>{k}</td>
                    {metrics.map((m, i) => (
                      <td key={i}>{m[k] ?? "—"}</td>
                    ))}
                  </tr>
                ))}
            </tbody>
          </table>
        </div>
        <p className="muted">
          — 表示不适用或缺少证据。
          {tab === 1
            ? "仅统计可调用 Skill 的题次，尝试调用不等于正文加载成功。"
            : tab === 4
              ? "费用按归档计价，离线任务不推算模型成本。"
              : "点击组名或高亮数字查看对应题次。"}
        </p>
      </div>
      <div className="card">
        {(!/^\d+$/.test(r.run_id) || !!r.assessments.human?.reviews || !!r.assessments.model?.reviews) && (
          <div className="ev-line">
            <h3>归档评语 · 全部题次</h3>
            {(["model", "human"] as const).map((k) => (
              <span className="tag" key={k}>
                {k === "model" ? "模型评语" : "人工复核"} ·{" "}
                {r.assessments[k]?.reviews ? r.assessments[k].reviews + " 条" : "未评"}
              </span>
            ))}
          </div>
        )}
        {Object.entries(r.offline_file_checks).map(([name, { total: t }]) => (
          <p key={name}>
            {label(name)} · 事后检查 {t.files} 份文件，发现错误 {t.flagged_wrong}，漏报 {t.missed_wrong}，误报{" "}
            {t.false_alert}。
          </p>
        ))}
        <details>
          <summary>计划、权限与版本指纹</summary>
          <pre>
            {format({
              framework: r.framework,
              permissions: r.permissions,
              limits: r.limits,
              plan: r.plan_sha,
              skills: r.skill_sha,
            })}
          </pre>
        </details>
      </div>
      <TrialTable restore={!target.rev} key={target.rev} report={r} scope={filter} initial={target.filters} />
    </>
  );
}

function Compare({ report: r }: { report: Evaluation }) {
  const policies = r.skill_arms.length > 0;
  const initial = choices(r);
  const [policy, fix] = useState(initial.policy);
  const [business, setBusiness] = useState(initial.business);
  const [skill, condition] = useState(initial.skill);
  const [before, from] = useState(initial.before);
  const [after, to] = useState(initial.after);
  const [flag, filter] = useState(initial.flag);
  const [scopeChanged, changed] = useState(false);
  const reportOnlyScope =
    !scopeChanged && params().get("scope")?.startsWith("positive/") ? params().get("scope")! : "";
  const criteria = { before, after, business, skill_arm: skill, policy, flag };
  useScope("candidates", r.run_id, {
    ...criteria,
    scope: business ? "business/" + business : skill ? "skill_arm/" + skill : reportOnlyScope,
    ...(scopeChanged ? { trial_business: "", trial_skill_arm: "", offset: "" } : {}),
  });
  const [ids, inspect] = useState<string[]>([]);
  const [limit, more] = useState(15);
  const variants = policy ? r.skill_arms : r.variants;
  const state = useQuery<Pair[]>(
    path(r.run_id) + "/comparisons" + query({ before, after, business, skill_arm: skill, policy }),
  );
  const pair = state.data?.[0];
  const m = pair?.metrics;
  const changes = pair?.changes.filter((t) =>
    flag === "harm"
      ? t.before && !t.after
      : flag === "fix"
        ? !t.before && t.after
        : flag === "field"
          ? t.lost.length > 0 || t.extra_after.some((k) => !t.extra_before.includes(k))
          : true,
  );
  const costs = policy
    ? [r.by_skill[before][policy], r.by_skill[after][policy]]
    : [before, after].map(
        (v) => (business ? r.by_business[business] : skill ? r.by_skill[skill] : r.overall)[v],
      );
  // Intersections have no aggregate cost in V1. Never display a broader total for a slice.
  const [a, b] = costs.map((group) => (business && (skill || policy) ? null : group.cost?.micro_cny));
  function reset() {
    more(15);
    filter("");
  }
  return (
    <div className="card">
      <div className="ev-line">
        <h3>同题同遍对比</h3>
        {m && (
          <a className="btn" href={path(r.run_id) + "/selection" + query(criteria)} download>
            导出当前对比 · {m.comparable} 对 / {2 * m.comparable} 题次
          </a>
        )}
      </div>
      <p className="muted">基准组 → 对照组。当前对比包含范围内所有配对，变化类型仅筛选下方列表。</p>
      {reportOnlyScope && (
        <p role="status">
          触发范围只用于报告汇总。此处对比和导出包含应触发及无需触发的全部配对，返回报告可查看原筛选。
        </p>
      )}
      <div className="ev-filters">
        <label>
          业务
          <select
            className="input"
            value={business}
            onChange={(e) => {
              reset();
              changed(true);
              setBusiness(e.target.value);
            }}
          >
            <option value="">全部业务</option>
            <Options items={r.businesses} />
          </select>
        </label>
        {policies && (
          <label>
            比较方式
            <select
              className="input"
              value={policy}
              onChange={(e) => {
                reset();
                changed(true);
                fix(e.target.value);
                condition("");
                from(e.target.value ? "C" : "baseline");
                to(e.target.value ? "D" : "checked");
              }}
            >
              <option value="">比较执行策略</option>
              {r.variants.map((k) => (
                <option key={k} value={k}>
                  {arm(k)}内比较 Skill
                </option>
              ))}
            </select>
          </label>
        )}
        {policies && !policy && (
          <label>
            Skill 条件
            <select
              className="input"
              value={skill}
              onChange={(e) => {
                reset();
                changed(true);
                condition(e.target.value);
              }}
            >
              <option value="">同条件配对</option>
              <Options items={r.skill_arms} groups />
            </select>
          </label>
        )}
      </div>
      <div className="ev-direction">
        <label>
          基准组
          <select
            className="input"
            value={before}
            onChange={(e) => {
              reset();
              if (e.target.value === after) to(before);
              from(e.target.value);
            }}
          >
            <Options items={variants} groups />
          </select>
        </label>
        <button
          className="btn"
          aria-label="互换组别"
          onClick={() => {
            reset();
            from(after);
            to(before);
          }}
        >
          ⇄
        </button>
        <label>
          对照组
          <select
            className="input"
            value={after}
            onChange={(e) => {
              reset();
              if (e.target.value === before) from(after);
              to(e.target.value);
            }}
          >
            <Options items={variants} groups />
          </select>
        </label>
      </div>
      {!pair || !m ? (
        <Status {...state} />
      ) : (
        <>
          <div className="ev-options">
            <div>
              配对题次<b>{m.comparable}</b>
            </div>
            <div>
              整题修复<b className="good">{m.fixed}</b>
            </div>
            <div>
              整题误伤<b className="bad">{m.harmed}</b>
            </div>
            <div>
              净变化
              <b>
                {m.fixed > m.harmed ? "+" : ""}
                {m.fixed - m.harmed}
              </b>
            </div>
          </div>
          {a != null && b != null ? (
            <p>
              两组估算费用　{money(a)} → {money(b)}　
              {a === b ? "持平" : (b > a ? "增加 " : "节省 ") + money(Math.abs(a - b))}
            </p>
          ) : (
            r.totals && <p className="muted">该组合条件暂无单独费用汇总，可查看逐题费用。</p>
          )}
          <p>
            按独立题汇总，改善 {pair.net_questions.better} 题，退化 {pair.net_questions.worse} 题，持平{" "}
            {pair.net_questions.same} 题。
          </p>
          {m.fixed_fields != null && (
            <p className="muted">
              字段修复 {m.fixed_fields}，受损 {m.harmed_fields}。其中两组均答错时，仍有 {m.fixed_both_failed}{" "}
              个字段修好、{m.harmed_both_failed} 个字段受损。
            </p>
          )}
          <div className="ev-switch">
            {[
              ["", "全部变化"],
              ["fix", "整题修复"],
              ["harm", "整题误伤"],
              ["field", "字段损失"],
            ].map(([k, n]) => (
              <button
                key={k}
                aria-pressed={flag === k}
                onClick={() => {
                  filter(k);
                  more(15);
                }}
              >
                {n}
              </button>
            ))}
          </div>
          <div className="ev-scroll">
            <table>
              <thead>
                <tr>
                  {["题号 · 遍次", arm(before), arm(after), "修复字段", "受损字段", "证据"].map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {changes?.slice(0, limit).map((t) => (
                  <tr key={t.before_id}>
                    <td>
                      {label(t.key.business)} · {t.key.case} · {t.key.repeat}
                      {policies && !policy ? " / " + t.key.candidate : ""}
                    </td>
                    <td>
                      <Badge ok={t.before} />
                    </td>
                    <td>
                      <Badge ok={t.after} />
                    </td>
                    <td>
                      {[
                        ...t.gained,
                        ...t.extra_before
                          .filter((k) => !t.extra_after.includes(k))
                          .map((k) => "移除多余 " + k),
                      ].join("、") || "—"}
                    </td>
                    <td>
                      {[
                        ...t.lost,
                        ...t.extra_after
                          .filter((k) => !t.extra_before.includes(k))
                          .map((k) => "新增多余 " + k),
                      ].join("、") || "—"}
                    </td>
                    <td>
                      <button className="ev-link" onClick={() => inspect([t.before_id, t.after_id])}>
                        并排查看
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!changes?.length && (
            <p className="muted">
              此范围内没有符合条件的判分变化。仍可在完整报告中打开单题，选择另一组对比实际交付。
            </p>
          )}
          {changes && changes.length > limit && (
            <button className="btn" onClick={() => more(limit + 15)}>
              查看更多 · 剩余 {changes.length - limit}
            </button>
          )}
          {ids.length > 0 && <Inspector id={r.run_id} ids={ids} close={() => inspect([])} />}
        </>
      )}
    </div>
  );
}

function subscribe(callback: () => void) {
  window.addEventListener("report-scope", callback);
  return () => window.removeEventListener("report-scope", callback);
}
export default function EvaluationResults({
  id,
  view,
  canIterate = false,
}: {
  id: string;
  view: "report" | "candidates";
  canIterate?: boolean;
}) {
  useSyncExternalStore(subscribe, () => location.hash);
  const state = useQuery<Evaluation>(path(id));
  const r = state.data;
  if (!r) return <Status {...state} />;
  if (!r.complete || r.valid !== r.planned) return <p role="alert">题次不完整，无法发布成绩。</p>;
  if (r.source === "workbook") return <WorkbookReport report={r} />;
  if (r.assessments.agent_execution) return <AgentExecutionReport key={r.run_id} report={r} />;
  const comparing = view === "candidates" && r.variants.length > 1;
  const scope = params().get("scope");
  const allowed = [
    ...r.businesses.map((b) => "business/" + b),
    ...r.skill_arms.map((a) => "skill_arm/" + a),
    ...Object.keys(r.by_scope).map((a) => "positive/" + a),
  ];
  if (!choices(r).valid || (scope && !allowed.includes(scope)) || !tabs[Number(params().get("tab")) || 0])
    return (
      <p role="alert">
        链接中的范围或组别无效。<a href={"#" + view + "/" + id}>清除条件重新查看</a>
      </p>
    );
  return (
    <div className="ev">
      <div className="card ev-banner">
        <div className="ev-line">
          <div>
            <small>
              {label(r.source)} · {agentLabel(r.framework) && agentLabel(r.framework) + " · "}
              {r.model || "无外部模型调用"}
            </small>
            <h2>{/^\d+$/.test(id) ? (r.task_name || label(r.businesses[0])) + " · #" + id : label(id)}</h2>
          </div>
          <div className="ev-actions">
            {!comparing && /^\d+$/.test(id) && ["imported", "simulation"].includes(r.source) && (
              <RegressionLink id={id} />
            )}
            <a className="btn" href={path(id) + "/export"} download>
              导出完整归档 · {r.valid} 题次
            </a>
            {r.variants.length > 1 && (
              <a className="btn primary" href={link(comparing ? "report" : "candidates", id)}>
                {comparing ? "查看完整报告" : "对比分组"} →
              </a>
            )}
          </div>
        </div>
        <div className="ev-facts">
          <span>完整运行 · {r.cases} 道独立题</span>
          <span>各答 {r.repeats} 遍</span>
          <span>
            {r.valid} / {r.planned} 题次
          </span>
          {r.totals ? (
            <>
              <span>
                {r.totals.calls} {r.source !== "historical" ? "次模型请求" : "次历史请求"}
              </span>
              <b>{r.totals.micro_cny == null ? "费用未知" : "估算 " + money(r.totals.micro_cny)}</b>
            </>
          ) : (
            <span>离线费用 ¥0</span>
          )}
        </div>
        {!comparing &&
          !params().get("scope") &&
          !params().get("policy") &&
          !params().get("business") &&
          !params().get("skill_arm") && <Headline report={r} />}
        {r.variants.includes("V1") && (
          <p>
            {r.source === "automatic"
              ? r.target === "prompt"
                ? "以系统提示词测试模型回答。"
                : (r.variants.includes("V2")
                    ? "固定加载两份正文，分别调用模型作答。"
                    : "固定加载 Skill 正文。") + "未测试 Agent 工具与自主加载。"
              : r.source === "deepseek"
                ? "两版均为可调用 Skill 的 Agent 实际交付。"
                : r.source === "simulation"
                  ? "只统计可调用 Skill 组。每版还会校验无 Skill 对照文件，不计入版本得分。"
                  : "仅评分导入答卷，无法推断工具执行和 Skill 加载情况。"}
          </p>
        )}
        {(r.source === "deepseek" || r.source === "automatic") && r.limits && (
          <p>
            本次上限 {r.limits.requests} 次。
            {r.totals?.micro_cny == null
              ? "未提供单价，仅核对请求数和 Token。"
              : "预留 ¥" + r.limits.micro_cny / 1e6 + "，按计划单价估算。"}
          </p>
        )}
        {!r.variants.includes("V1") && (r.source === "simulation" || r.source === "imported") && (
          <p className="muted">
            {r.source === "simulation"
              ? "脚本预设答案和加载行为，仅验证执行流程。"
              : "仅评分导入答卷，无法推断工具执行和 Skill 加载情况。"}
          </p>
        )}
      </div>
      {!comparing && params().get("policy") && (
        <p>报告汇总各执行策略，返回对比可继续查看指定策略内的 Skill 差异。</p>
      )}
      {!comparing && params().get("business") && params().get("skill_arm") && (
        <p>报告汇总该业务的全部 Skill 条件，返回对比可继续查看指定条件。</p>
      )}
      {r.source === "automatic" && /^\d+$/.test(id) && (
        <EvaluationIteration key={r.seal} report={r} writable={canIterate} />
      )}
      {r.source === "automatic" && <ModelResults id={id} />}
      {/^\d+$/.test(id) && <EvaluationApproval key={r.run_id} report={r} />}
      {comparing ? <Compare report={r} /> : <Overview report={r} />}
    </div>
  );
}
