import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "vite";

const load = file => JSON.parse(readFileSync(new URL(
  "../../../docs/checkpoints/2026-12-31/agent-execution-01/" + file, import.meta.url
)));
const saved = load("report.json");
const rows = load("trials.json").map((row, i) => ({ ...row, trial_id: "trial-" + i, family: "fixture" }));
const assessment = { ...saved, rows };
const archived = {
  run_id: "p3-agent-execution-01", source: "simulation", variants: ["C","D"],
  businesses: ["store-roster"],
  valid: saved.valid, planned: saved.planned, repeats: saved.repeats, cases: saved.independent_tasks,
  framework: saved.framework, offline: saved.offline, assessments: { agent_execution: assessment },
};

const { output } = await build({
  root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
  build: {
    ssr: "src/components/AgentExecutionReport.tsx", write: false,
    rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
  },
});
const { default: Report, AgentWrites } = await import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"));
const render = (report = archived) => renderToStaticMarkup(createElement(Report, { report }));
const rowHtml = row => renderToStaticMarkup(createElement(AgentWrites, { row }));

test("scripted archive shows independent tasks, attempts, official results, tool vs business recovery and local usage", () => {
  const html = render();
  for (const fact of ["门店排期", "11 道独立题", "4 个题族", "44 题次", "预设脚本", "官方通过 28/44",
    "工具动作 184 次", "写入 60 次", "同操作恢复 4/8", "业务纠正 12/20", "误改 16/40", "完全恢复 12/16",
    "仍有误改 4", "由对改错 4", "无文件 4", "回复一致 36", "一致但文件错误 12", "回复冲突 4",
    "初态核验 44/44", "额外变动 0", "本地脚本响应 228 次", "外部调用 0 次",
    "/api/runs/p3-agent-execution-01/evaluation/export"]) assert.ok(html.includes(fact), fact);
  assert.equal((html.match(/data-case=/g) ?? []).length, 44);
  assert.match(html, /Agent 执行与交付 · 门店排期<\/h2>/);
  assert.doesNotMatch(html, /undefined|NaN|自动迭代|定时回归|第二稿|真实模型费用|换稿|deepseek-flash/);
});

test("both arms are stratified, no route grade for C, no recovery opportunity shown as unmeasured", () => {
  const html = render();
  for (const fact of ["C · 无 Skill", "D · 可调用 Skill", "应触发", "不应触发", "已加载 14", "漏加载 2", "误加载 2"])
    assert.ok(html.includes(fact), fact);
  assert.match(html, /C · 无 Skill[\s\S]+14\/22[\s\S]+D · 可调用 Skill[\s\S]+14\/22/);
  assert.match(html, /不应触发[^<]*<\/t[dh]>.*?未测/);
  assert.doesNotMatch(html, /0\/0/);
  const missed = html.match(/<tr data-case="s07" data-variant="C".*?<\/tr>/)?.[0];
  assert.ok(missed);
  assert.doesNotMatch(missed, /漏加载/);
  assert.match(html, /<tr data-case="s11" data-variant="D".*?无文件.*?未通过.*?查看证据/);
});

test("write evidence names recovered, unresolved and lost fields and does not invent a missing file", () => {
  const evidence = id => rowHtml(rows.find(row => row.key.case === id));
  assert.match(evidence("s02"), /误改.*?北岚西店.*?修复.*?北岚西店/);
  assert.match(evidence("s03"), /仍有误改.*?星港店/);
  assert.match(evidence("s05"), /丢失.*?南荻店/);
  assert.match(evidence("s11"), /无文件/);
  assert.doesNotMatch(evidence("s11"), /已恢复|无误改|交付正确/);
});

test("new tasks use the current run path, archive data cannot certify missing or duplicate evidence", () => {
  const html = render({ ...archived, run_id: "42", task_name: "新任务" });
  assert.match(html, /新任务/);
  assert.match(html, /\/api\/runs\/42\/evaluation\/export/);
  assert.doesNotMatch(html, /门店排期/);
  for (const agent_execution of [undefined, { ...assessment, rows: rows.slice(1) },
    { ...assessment, rows: [rows[1], ...rows.slice(1)] }, { ...assessment, protocol: "other" }]) {
    const failed = render({ ...archived, assessments: { agent_execution } });
    assert.match(failed, /证据不完整/);
    assert.doesNotMatch(failed, /官方通过|查看证据/);
  }
});

test("contradictory absent-file or incomplete trigger evidence does not certify a delivery", () => {
  const missing = rows.find(r => r.status === "no_file");
  const incomplete = structuredClone(assessment);
  delete incomplete.arms.C.by_trigger.should_not_load;
  for (const agent_execution of [
    { ...assessment, rows: rows.map(r => r === missing ? { ...r, reward: { overall: 1 } } : r) },
    { ...assessment, rows: rows.map(r => r === missing ? { ...r, trial_id: "" } : r) },
    incomplete,
  ]) {
    const html = render({ ...archived, assessments: { agent_execution } });
    assert.match(html, /证据不完整/);
    assert.doesNotMatch(html, /官方通过/);
  }
});

test("workspace warning and restored-then-relapsed field remain independent of final score", () => {
  const source = rows.find(row => row.key.case === "s02");
  const first = source.writes[0];
  const further = { ...source, writes: [...source.writes, { ...first, lost: ["北岚西店"] }],
    status: "relapsed", input_verifier_disagreement: true, file_correct: false, reward: { overall: 0, input_preserved: 0 },
    protected: { ...source.protected, restored: [], remaining: ["北岚西店"] },
    workspace: { ...source.workspace, unexpected_change: true, extra_files: 1 } };
  const html = rowHtml(further);
  assert.match(html, /修好后复发/);
  assert.match(html, /丢失 北岚西店/);
  assert.match(html, /评分记录有分歧/);
  assert.match(html, /额外文件 1/);
  assert.doesNotMatch(html, /官方通过/);
});

test("official input guard and file grade remain independent", () => {
  const row = rows.find(row => row.status === "clean");
  const html = rowHtml({ ...row, reward: { ...row.reward, overall: 0, input_preserved: 0 },
    workspace: { ...row.workspace, unexpected_change: true, input_changed: true } });
  assert.match(html, /官方未通过.*?输入未保留/);
  assert.match(html, /第 1 次 · 文件正确/);
});
