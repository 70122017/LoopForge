/// <reference types="vite/client" />
import { writable, useIdentity } from "../Access";
import BusinessForm from "./BusinessForm";
import DatasetGrid from "./DatasetGrid";
import AnswerGrid from "./AnswerGrid";
import { useState, useEffect } from "react";
import type { Project } from "../hooks/useApi";
import { agentLabel, arm, format, Mode, Plan, request, useQuery } from "../hooks/evaluation";
import { rememberRun } from "./RunPicker";

const required = ["SKILL.md", "dataset.jsonl", "config.yaml"];
const files = [...required, "checks.yaml"];
const executionFiles = [...required, "fixture.jsonl", "probes.jsonl"];
const modes: [Mode, string, string][] = [
  ["imported", "导入答卷", "已有答案，只核对业务结果"],
  ["simulation", "脚本模拟", "预设响应，核对多组文件交付"],
  ["agent_execution", "执行与恢复", "离线检查误改、纠错和最终交付"],
  ["deepseek", "DeepSeek 在线实测", "真实模型作答及文件交付，按次计费"],
];
const examples = import.meta.glob<string>(
  "../../../../examples/skill-packs/cold-receipt/{SKILL.md,config.yaml,dataset.jsonl,checks.yaml,fixture.jsonl}",
  {
    query: "?raw",
    import: "default",
    eager: true,
  },
);
const namedFiles = (entries: Record<string, string>) =>
  Object.fromEntries(Object.entries(entries).map(([k, v]) => [k.split("/").pop()!, v]));
const sample = namedFiles(examples);
const executionExamples = import.meta.glob<string>(
  "../../../../examples/agent-execution/library-transfer/{SKILL.md,config.yaml,dataset.jsonl,fixture.jsonl,probes.jsonl}",
  { query: "?raw", import: "default", eager: true },
);
const executionSample = namedFiles(executionExamples);

function validate(text: string, plan: Plan) {
  const lines = text.trim().split(/\r?\n/);
  if (!text.trim()) return "请先上传或粘贴脚本、答卷。";
  if (lines.length !== plan.template.length)
    return "需要 " + plan.template.length + " 行，目前有 " + lines.length + " 行。";
  const key = (r: Plan["template"][number]) => JSON.stringify([r.case, r.candidate, r.repeat, r.contract]);
  const expected = new Set(plan.template.map(key));
  for (const [n, line] of lines.entries()) {
    const prefix = "第 " + (n + 1) + " 行";
    try {
      const row = JSON.parse(line);
      if (!expected.delete(key(row))) return prefix + "重复或与计划不符，请使用本次预览的模板。";
      if (typeof row.answer !== "string") return prefix + "的 answer 必须是原始字符串。";
      if (plan.preview.mode === "simulation" && typeof row.load_skill !== "boolean")
        return prefix + "的 load_skill 必须为 true 或 false。";
    } catch {
      return prefix + "不是有效 JSON。";
    }
  }
  return "";
}

const storageKey = "loopforge.pack.draft.v1";
const second = "SKILL.v2.md";
type Draft = {
  agent?: "opencode" | "pi";
  project: string;
  newName: string;
  name: string;
  mode: Mode;
  pack: Record<string, string>;
  text: string;
  paired: boolean;
};
function readDraft(): { current?: Draft; backup?: Draft } {
  try {
    return JSON.parse(sessionStorage.getItem(storageKey) || "{}") || {};
  } catch {
    return {};
  }
}
export default function EvaluationForm() {
  const { user, refreshProjects } = useIdentity();
  const [saved] = useState(readDraft);
  const [retryExecution] = useState(() =>
    typeof window !== "undefined" && window.location.hash === "#create/pack/agent_execution"
  );
  const draft = retryExecution && saved.current?.mode !== "agent_execution" ? undefined : saved.current;
  const [backup, saveBackup] = useState(!draft && saved.current ? saved.current : saved.backup);
  const [agent, setAgent] = useState<"opencode" | "pi">(draft?.agent ?? "opencode");
  const [paired, pair] = useState(draft?.paired ?? false);
  const [storageFailed, setStorageFailed] = useState(false);

  const [cap, capSet] = useState("");
  const [calls, callSet] = useState("");
  const [approved, approve] = useState(false);
  const [token, access] = useState("");
  const [mode, setMode] = useState<Mode>(draft?.mode ?? (retryExecution ? "agent_execution" : "imported"));
  const live = mode === "deepseek";
  const execution = mode === "agent_execution";
  const status = useQuery<{ enabled: boolean; pi_enabled: boolean; automatic: boolean }>(live ? "/api/evaluations/runtime" : null);
  const enabled = agent === "pi" ? status.data?.pi_enabled : status.data?.enabled;
  const projects = useQuery<Project[]>("/api/projects");
  const [quick, setQuick] = useState(false);
  const [created, add] = useState<Project[]>([]);
  const [project, select] = useState(draft?.project ?? "");
  const [newName, setNew] = useState(draft?.newName ?? "");
  const [name, setName] = useState(draft?.name ?? "");
  const [pack, edit] = useState<Record<string, string>>(draft?.pack ?? {});
  const [focus, show] = useState(files[0]);
  const [plan, freeze] = useState<Plan>();
  const [text, answer] = useState(draft?.text ?? "");
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const current = { agent, project, newName, name, mode, pack, text, paired };
  const requiredFiles = execution ? executionFiles : paired ? [...required, second] : required;
  const activeFiles = mode === "simulation" ? [...files, ...(paired ? [second] : [])] : requiredFiles;
  useEffect(() => {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({ current, backup }));
      setStorageFailed(false);
    } catch {
      setStorageFailed(true);
    }
  }, [project, newName, name, mode, pack, text, paired, backup, agent]);
  function protect() {
    if (!text) return true;
    if (!confirm("更改配置会使旧答卷失效。保留当前版本为上一份草稿并清空工作区答卷？")) return false;
    saveBackup(current);
    answer("");
    return true;
  }
  function restore() {
    if (!backup || !confirm("恢复上一份草稿？当前版本会保留为备份。")) return;
    saveBackup(current);
    change();
    select(backup.project);
    setNew(backup.newName);
    setName(backup.name);
    setMode(backup.mode);
    edit(backup.pack);
    pair(backup.paired);
    setAgent(backup.agent ?? "opencode");
    answer(backup.text);
    show(files[0]);
  }
  function clearDraft() {
    if (!confirm("确定清空本页草稿及备份？")) return;
    try {
      sessionStorage.removeItem(storageKey);
    } catch {}
    location.reload();
  }
  function change() {
    approve(false);
    access("");
    freeze(undefined);
    fail("");
  }
  function switchMode(next: Mode) {
    if (mode === next || !protect()) return;
    // Probe data and scripted answers must never carry over into an online task.
    if (execution || next === "agent_execution") {
      if (!text && Object.values(pack).some(Boolean)) {
        if (!confirm("执行与恢复使用单独的五份文件。备份当前任务包并切换？")) return;
        saveBackup(current);
      }
      edit({});
      setName("");
      pair(false);
      setAgent("opencode");
    }
    change();
    setMode(next);
    show(files[0]);
  }
  function demo() {
    if (!protect()) return;
    if (!text && Object.values(pack).some(Boolean)) {
      if (!confirm("载入示例并备份原任务包？")) return;
      saveBackup(current);
    }
    change();
    pair(false);
    edit(execution ? executionSample : Object.fromEntries(files.map((k) => [k, sample[k]])));
    show(files[0]);
    if (!execution) {
      setMode("simulation");
      answer(sample["fixture.jsonl"]);
    }
    setName(execution ? "图书调拨" : "冷链到货验收");
    if (!project && !newName.trim() && user.can_create) setNew("离线评测示例");
  }
  async function upload(input: HTMLInputElement, onlyEvidence = false) {
    const selected = Array.from(input.files || []);
    input.value = "";
    if (!selected.length) return;
    if (execution) change();
    setBusy(true);
    fail("");
    try {
      const next: Record<string, string> = {};
      const allowed = execution ? executionFiles : [...files, second];
      for (const f of selected) {
        if (
          !onlyEvidence &&
          (!allowed.includes(f.name) || Object.hasOwnProperty.call(next, f.name))
        )
          throw Error("请上传规定文件名的任务包，不能重复或包含脚本代码。");
        if (f.size > 2097152) throw Error("文件超过 2 MiB。");
        next[f.name] = new TextDecoder("utf-8", { fatal: true }).decode(await f.arrayBuffer());
      }
      if (onlyEvidence) {
        if (text && !confirm("替换现有答卷并备份？")) return;
        if (text) saveBackup(current);
        answer(next[selected[0].name]);
      } else {
        if (!protect()) return;
        if (!text && Object.keys(next).some((k) => pack[k] && pack[k] !== next[k])) {
          if (!confirm("替换已有任务包内容并备份？")) return;
          saveBackup(current);
        }
        if (next[second]) pair(true);
        change();
        edit((execution ? executionFiles : required).every((k) => next[k]) ? next : { ...pack, ...next });
        show(mode === "imported" && selected[0].name === "checks.yaml" ? files[0] : selected[0].name);
      }
    } catch (e) {
      fail((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function preview() {
    change();
    setBusy(true);
    try {
      let id = Number(project);
      const data = Object.fromEntries(
        activeFiles
          .filter((k) => k !== "checks.yaml" || (mode === "simulation" && pack[k]?.trim()))
          .map((k) => [k, pack[k]]),
      );
      if (!id && !user.can_create) throw Error("请选择可编辑的项目。");
      if (!name.trim() || (!id && !newName.trim())) throw Error("请填写任务名称并选择或填写项目。");
      for (const k of requiredFiles)
        if (!data[k]?.trim()) {
          show(k);
          throw Error("请补充 " + k);
        }
      const budget = { requests: Number(calls), micro_cny: Math.round(Number(cap) * 1e6) };
      if (
        live &&
        (!Number.isSafeInteger(budget.requests) ||
          budget.requests < 1 ||
          !Number.isSafeInteger(budget.micro_cny) ||
          budget.micro_cny < 1)
      )
        throw Error("请填写本轮请求次数和费用上限。");
      const result = await request<Plan>("/api/evaluations/preview", {
        ...(id ? { project_id: id } : { new_project: newName.trim() }),
        name: name.trim(),
        mode,
        files: data,
        ...(mode !== "imported" ? { agent: execution ? "opencode" : agent } : {}),
        ...(live ? { budget } : {}),
      });
      if (!id) {
        id = result.preview.project_id;
        add((prev) => [...prev, { id, name: newName.trim(), adapter_type: "offline", created_at: "" }]);
        select(String(id));
        await refreshProjects();
      }
      freeze(result);
      requestAnimationFrame(() => document.getElementById("ev-confirm")?.scrollIntoView({ block: "start" }));
    } catch (e) {
      const message = (e as Error).message;
      const file = activeFiles.find((f) => message.includes(f));
      if (file) show(file);
      fail(message);
    } finally {
      setBusy(false);
    }
  }
  async function start() {
    if (!plan) return;
    const problem = live
      ? (approved && token ? "" : "请确认预算并填写本机执行口令")
      : execution ? "" : validate(text, plan);
    if (problem) {
      fail(problem);
      return;
    }
    fail("");
    setBusy(true);
    try {
      const result = await request<{ run_id: number }>("/api/evaluations/runs", {
        plan_id: plan.plan_id,
        seal: plan.seal,
        evidence_jsonl: live || execution ? "" : text.trim(),
        ...(live ? { approve_budget: plan.preview.limits, access_token: token } : {}),
      });
      try {
        sessionStorage.removeItem(storageKey);
      } catch {}
      rememberRun(result.run_id);
      window.location.hash = "monitor/" + result.run_id;
    } catch (e) {
      fail((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const sim = mode === "simulation";
  if (quick) return <BusinessForm back={() => setQuick(false)} />;
  const p = plan?.preview;
  return (
    <div className="ev">
      <p className="entry-intro">
        看 Agent 如何读取文件、使用技能和交付结果。想查误改和纠错，选择「执行与恢复」。
        <a href="#report/p3-agent-execution-01">查看门店排期报告 →</a>
      </p>
      <details className="prep-guide"><summary>我需要准备什么？</summary>
        <p>一份 SKILL.md 写明操作要求，dataset.jsonl 提供任务、输入和预期结果，config.yaml 指定评分方式与重复次数。可载入下方示例，逐个替换文件内容。</p>
        {execution ? (
          <p>参考答案和交付文件使用单层 JSON 对象。沿用示例的 strict_json 评分方式，deepseek-flash 仅标记模拟协议。fixture.jsonl 每题指定加载选择和交付内容。
            probes.jsonl 标明不可改动的字段，可设置中间稿、读回、未交文件和回复内容。五份文件可按示例编辑。</p>
        ) : (
          <p>想了解提供技能有没有帮助，选择单份四组，重点比较无技能与可调用技能的交付。已有两个版本，选择两版同题对比。</p>
        )}
      </details>
      <div className="ev-line ev-draft">
        <span role="status">
          {storageFailed
            ? "草稿空间不足或浏览器禁止存储，请下载备份。"
            : "草稿保存在本标签页，提交后清除。刷新后请重新预览。"}{" "}
        </span>
        <div className="ev-actions">
          {backup && (
            <button disabled={busy} className="btn" onClick={restore}>
              恢复上一份草稿
            </button>
          )}
          {text && (
            <a
              download="answers.jsonl"
              href={"data:application/x-ndjson;charset=utf-8," + encodeURIComponent(text)}
            >
              备份答卷
            </a>
          )}
          <button className="ev-link" disabled={busy} onClick={clearDraft}>
            清空草稿
          </button>
        </div>
      </div>
      <fieldset disabled={busy} className="card task-form">
        <div className="ev-line">
          <h3>01　选择执行方式</h3>
          {!execution && <button className="btn" onClick={() => setQuick(true)}>Excel 快速换稿</button>}
          <button className="btn" onClick={demo}>
            {execution ? "载入图书调拨示例" : "载入示例任务"}
          </button>
        </div>
        <div className="mode-options ev-modes" style={{gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 190px), 1fr))"}}>
          {modes.map(([m, title, hint]) => (
            <button key={m} aria-pressed={mode === m} onClick={() => switchMode(m)}>
              <b>{title}</b>
              <small>{hint}</small>
            </button>
          ))}
        </div>
        {execution && (
          <p>
            本机用 OpenCode 在 Harbor 沙箱中实际读写文件。每题分别测无 Skill 和可调用 Skill 两组。
            动作和回复由数据预设，不调用模型，不需要密钥。结果仅用于核查执行过程，不能判断模型的自主纠错能力。
          </p>
        )}
        {(sim || live) && (
          <div className="grid two ev-space">
            <label>
              Agent 执行框架
              <select className="input" aria-label="Agent 执行框架" value={agent} onChange={(e) => {
                change();
                setAgent(e.target.value === "pi" ? "pi" : "opencode");
              }}>
                <option value="opencode">OpenCode 1.19.5（默认）</option>
                <option value="pi">Pi 1.10.0</option>
              </select>
            </label>
            <p className="muted">
              {agent === "pi" ? "Pi 用 read 读取完整 SKILL.md，需本地安装 Pi 和 Node.js。" : "OpenCode 通过 skill 工具加载正文。"}
              两种框架均由 Harbor 执行。
              {live ? "模型自行决定是否加载可用的 Skill，每次模型请求均计入本轮预算。" : "脚本决定是否加载，不能据此比较模型能力。"}
            </p>
          </div>
        )}
        {live && (
          <>
            <p>
              仅连接官方 DeepSeek，使用 deepseek-flash 和 strict_json。按项目估价，每百万输入 / 输出 Token 为
              ¥2 / ¥8。未确认前不会发出请求。
            </p>
            <div className="grid two">
              <label>
                请求上限（含工具调用）
                <input
                  type="number"
                  min="1"
                  className="input"
                  value={calls}
                  onChange={(e) => {
                    change();
                    callSet(e.target.value);
                  }}
                />
              </label>
              <label>
                费用上限（元）
                <input
                  type="number"
                  min="0.000001"
                  step="0.01"
                  className="input"
                  value={cap}
                  onChange={(e) => {
                    change();
                    capSet(e.target.value);
                  }}
                />
              </label>
            </div>
            {!enabled && (
              <p role="status">
                在线执行未就绪。可以预览。请由维护人员配置模型密钥、独立执行口令与本机沙箱。
              </p>
            )}
          </>
        )}
        {!execution && <div className="ev-switch">
          {[false, true].map((value) => (
            <button
              key={String(value)}
              aria-pressed={paired === value}
              onClick={() => {
                if (value !== paired && protect()) {
                  pair(value);
                  show(files[0]);
                  change();
                }
              }}
            >
              {value ? "两版 Skill 同题对比" : "单份 Skill 四组评测"}
            </button>
          ))}
        </div>}
        {!execution && paired && (
          <p>
            原稿放入 SKILL.md，第二稿放入 SKILL.v2.md。两版共用题单和评分规则。
            {live
              ? "两版各用可调用 Skill 的 Agent 独立交付文件。"
              : sim
                ? "每版分别运行四组脚本，仅比较可调用 Skill 的 D 组。"
                : "每题每遍填两份已有答卷，无须准备四组。"}
          </p>
        )}
        <div className="grid two">
          <label>
            所属项目
            <select
              className="input"
              value={project}
              onChange={(e) => {
                change();
                select(e.target.value);
              }}
            >
              <option value="">{user.can_create ? "新建项目" : "请选择可编辑的项目"}</option>
              {[
                ...created,
                ...(projects.data || []).filter(
                  (p) => writable(user, p.id) && !created.some((c) => c.id === p.id),
                ),
              ].map((proj) => (
                <option key={proj.id} value={proj.id}>
                  {proj.name} · #{proj.id}
                </option>
              ))}
            </select>
          </label>
          <label>
            任务名称
            <input
              className="input"
              maxLength={100}
              placeholder={execution ? "例如，图书调拨" : "例如，到货单校验"}
              value={name}
              onChange={(e) => {
                change();
                setName(e.target.value);
              }}
            />
          </label>
          {!project && user.can_create && (
            <label>
              新项目名称 · 预览时创建
              <input
                className="input"
                maxLength={200}
                placeholder="输入项目名称"
                value={newName}
                onChange={(e) => {
                  change();
                  setNew(e.target.value);
                }}
              />
            </label>
          )}
        </div>
        {projects.error && (
          <p role="alert">
            项目读取失败{" "}
            <button className="btn" onClick={projects.retry}>
              重试
            </button>
          </p>
        )}
        <div className="ev-line ev-space">
          <h3>02　任务包</h3>
          <label className="btn file-link">
            选择任务包文件
            <input
              className="review-upload"
              type="file"
              multiple
              accept=".md,.jsonl,.yaml"
              onChange={(e) => upload(e.currentTarget)}
            />
          </label>
        </div>
        <p className="muted">
          按文件名上传或直接编辑。config.yaml 决定业务、评分器和重复次数。
          {execution
            ? "五份文件都要提供。只接收文本数据，请勿上传代码、密钥或本机路径。"
            : live
            ? "在线使用真实工具，题面和输入会交给模型。"
            : sim
              ? "模拟使用 deepseek-flash 协议和 strict_json，checks.yaml 可选，仅做事后检查。"
              : "工具、路由与回复一致性将记为未评。"}
        </p>
        {!execution && <DatasetGrid
          apply={(data) => {
            if (pack["dataset.jsonl"] && !text && !confirm("替换已有题单并备份？")) return false;
            if (!protect()) return false;
            if (!text && pack["dataset.jsonl"]) saveBackup(current);
            change();
            edit({ ...pack, "dataset.jsonl": data });
            show("dataset.jsonl");
            return true;
          }}
        />}
        <div className="ev-switch">
          {activeFiles.map((k) => (
            <button aria-pressed={focus === k} key={k} onClick={() => show(k)}>
              {pack[k]?.trim() ? "已读入 · " : ""}
              {k}
            </button>
          ))}
        </div>
        <textarea
          className="textarea ev-editor"
          rows={7}
          aria-label={focus}
          placeholder={"粘贴 " + focus + " 的 UTF-8 正文"}
          value={pack[focus] || ""}
          onChange={(e) => {
            if (!protect()) return;
            change();
            edit({ ...pack, [focus]: e.target.value });
          }}
        />
        <div className="ev-line ev-space">
          <span className="muted">
            仅限可信任务包 · 单次请求 ≤ 2 MiB · {live ? "确认后会计费" : "不调用付费模型"}
          </span>
          <button className="btn primary" onClick={preview} disabled={!!plan}>
            {plan ? "计划已冻结" : busy ? "处理中…" : "预览评测计划"}
          </button>
        </div>
        {!plan && error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
      </fieldset>
      {p && plan && (
        <fieldset className="card task-form" id="ev-confirm" disabled={busy}>
          <div className="ev-line">
            <h3>03　{execution ? "确认离线执行计划" : "确认计划与" + (live ? "预算" : sim ? "脚本" : "答卷")}</h3>
            <span className="tag">
              外部请求 {p.limits.requests} · ¥{p.limits.micro_cny / 1e6}
            </span>
          </div>
          <p>
            {p.business}　{p.cases} 题 × {Object.keys(p.variants).length} 组 × {p.repeats} 遍 ={" "}
            <b>{p.planned} 题次</b>　·　{p.grader}
          </p>
          <p className="muted">
            项目 #{p.project_id} · {p.framework && agentLabel(p.framework) + " · "}
            {execution ? "预设读写与回复，实际采集工具和交付记录。" : <>
              配置模型 {p.configured_model} · {live ? "通过原站网关执行。" : "仅用于标记协议，不连接外部模型。"}
            </>}
          </p>
          {paired && sim && (
            <p>
              另有 {p.planned} 次无 Skill
              对照文件交付用于校验，不计入两版得分。每版脚本独立指定答案与加载行为，不能证明模型改进。
            </p>
          )}
          <div className="ev-options">
            {Object.entries(p.variants).map(([id, v]) => (
              <div key={id}>
                <b>{arm(id)}</b>
                <small>
                  {live
                    ? v.tools.join(" / ") || "模型直接作答"
                    : sim || execution
                      ? v.tools.join(" / ") || "脚本答卷"
                      : "独立答卷"}
                </small>
              </div>
            ))}
          </div>
          <details>
            <summary>执行权限与文件指纹</summary>
            <pre>{format({ permissions: p.permissions, manifest: p.manifest, seal: plan.seal })}</pre>
          </details>
          {execution ? (
            <p>五份文件已随计划冻结。确认后按预设操作执行，分别核对受保护字段、失败操作是否恢复、文件与最终回复。</p>
          ) : live ? (
            <div>
              <p>
                本轮发送给 DeepSeek 的内容包括{p.disclosure}
                每次请求前先预留费用，超限或回执不完整时停止，不自动补跑。
              </p>
              <label>
                本机执行口令（请勿填写 API Key）
                <input
                  type="password"
                  autoComplete="off"
                  className="input"
                  disabled={!enabled}
                  value={token}
                  onChange={(e) => access(e.target.value)}
                />
              </label>
              <label>
                <input
                  type="checkbox"
                  disabled={!enabled}
                  checked={approved}
                  onChange={(e) => approve(e.target.checked)}
                />{" "}
                仅同意本次范围，最多 {p.limits.requests} 次请求、¥{p.limits.micro_cny / 1e6}
              </label>
            </div>
          ) : (
            <>
              <p className="muted">
                {sim
                  ? "每题填写脚本答卷和加载选择。同一脚本复用到各遍。模拟只验证流程，不能估计模型收益。"
                  : "可直接用表格填答，或下载模板填写 answer 字符串并保留原有编号和 contract。"}{" "}
                共 {plan.template.length} 行 JSONL。
              </p>
              <div className="ev-actions">
                <a
                  className="btn"
                  download="template.jsonl"
                  href={
                    "data:application/x-ndjson;charset=utf-8," +
                    encodeURIComponent(plan.template.map((r) => JSON.stringify(r)).join("\n"))
                  }
                >
                  下载模板
                </a>
                <label className="btn file-link">
                  读取 JSONL
                  <input
                    className="review-upload"
                    type="file"
                    accept=".jsonl"
                    onChange={(e) => upload(e.currentTarget, true)}
                  />
                </label>
              </div>
              <AnswerGrid
                plan={plan}
                text={text}
                dataset={pack["dataset.jsonl"]}
                update={(v) => {
                  answer(v);
                  fail("");
                }}
              />
              <textarea
                className="textarea ev-editor"
                rows={6}
                aria-label="执行证据"
                placeholder="粘贴填写后的 JSONL"
                value={text}
                onChange={(e) => {
                  answer(e.target.value);
                  fail("");
                }}
              />
            </>
          )}
          {error && (
            <p className="form-error" role="alert">
              {error}
            </p>
          )}
          <div className="ev-line ev-space">
            <span className="muted">
              {live && !enabled
                ? "已完成预览。执行口令、服务端密钥或沙箱尚未就绪，不能提交。"
                : "确认后写入原站数据库，评测服务自动领取。"}
            </span>
            <button
              className="btn primary"
              onClick={start}
              disabled={live && (!enabled || !token || !approved)}
            >
              {busy ? "提交中…" : live ? "确认并开始付费评测" : execution ? "确认执行" : "确认并创建评测"}
            </button>
          </div>
        </fieldset>
      )}
    </div>
  );
}
