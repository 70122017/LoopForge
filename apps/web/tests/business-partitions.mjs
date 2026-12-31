// The workbench must separate holdouts before the automatic preview request.
import assert from "node:assert/strict";
import { test } from "node:test";
import { resolve } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "vite";

async function load(name) {
  const { output } = await build({
    root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
    build: {
      ssr: "src/components/" + name + ".tsx", write: false,
      rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
    },
  });
  return import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"));
}
const form = await load("TestCases");
const excel = await load("ExcelUpload");
const initial = form.initialCases();
const rows = ["改签", "改签", "退票", "退票", "赠票", "赠票"].map((family, i) => ({
  ...initial.rows[0], question: "票号" + i, answer: JSON.stringify({ 操作: family, 座位: i }), family,
}));
const cases = { ...initial, grader: "strict_json", rows };
const ids = text => text.split("\n").filter(Boolean).map(line => JSON.parse(line).id);

test("evaluation-only duplicate warning precedes the payment control", async () => {
  const { BatchConfirmation } = await load("Automatic");
  const batch = {
    cases: 2, repeats: 1, target: "prompt", variants: ["V1"], grader: "exact", disclosure: "说明",
    routes: [{ label: "离线", model: "mock", id: "1", ready: true, limits: { requests: 2 } }],
    budget: { requests: 2 }, iteration_warning: "输入重复，不能继续自动迭代",
  };
  const html = renderToStaticMarkup(createElement(BatchConfirmation, { batch, start: () => {} }));
  assert.match(html, /输入重复，不能继续自动迭代.*确认并开始付费评测/);
});

test("manual business families survive input and older files keep the manual marker", () => {
  assert.equal(JSON.parse(form.dataset(cases).split("\n")[0]).family, "改签");
  assert.equal(JSON.parse(form.dataset({ ...cases, rows: [{ ...rows[0], family: undefined }] })).family, "manual");
  const html = renderToStaticMarkup(createElement(form.CaseEditor, { cases, change: () => {} }));
  assert.match(html, /aria-label="业务分组1"/);
});

test("the legacy single-partition upload cannot silently import reserved answers", async t => {
  t.mock.method(globalThis, "fetch", async () => Response.json({ dataset: "do not use", partitions: { "赠票": "locked_test" } }));
  await assert.rejects(excel.readSheet(new Blob(["fake"]), "automatic"), /分区/);
});

test("a family stays whole, only development reaches the initial assessment and risk options", async () => {
  const { partitionCases, CasePartitions } = await load("CasePartitions");
  const assignments = { 改签: "train", 退票: "validation", 赠票: "locked_test" };
  const split = partitionCases(form.dataset(cases), assignments, true);
  assert.deepEqual(ids(split.payload.dataset), ["q1", "q2"]);
  assert.deepEqual(ids(split.payload.reserved_cases.validation), ["q3", "q4"]);
  assert.deepEqual(ids(split.payload.reserved_cases.locked_test), ["q5", "q6"]);
  assert.deepEqual(split.fields, { 操作: ['"改签"'], 座位: ["0", "1"] });
  assert.deepEqual(split.counts.locked_test, { cases: 2, families: 1 });
  const page = renderToStaticMarkup(createElement(CasePartitions, { split, assignments, set: () => {} }));
  assert.match(page, /独立验收 2 题/);
  assert.doesNotMatch(page, /票号[0-9]/);
  const legacy = partitionCases(form.dataset(cases), undefined, false);
  assert.deepEqual(legacy.payload, { dataset: form.dataset(cases) });
  assert.equal(legacy.counts.train.cases, 6);
  assert.equal(legacy.counts.train.families, 3);
});

test("editing a group cannot silently reset its reserved rows to development", async () => {
  const { partitionCases } = await load("CasePartitions");
  const split = partitionCases(form.dataset(cases), { 改签: "train", 退票: "validation" }, true);
  assert.match(split.issue, /分区/);
  assert.deepEqual(ids(split.payload.dataset), ["q1", "q2"]);
});

test("cases.json preserves reservations across reload and plain legacy files replace them", async () => {
  const { partitionCases } = await load("CasePartitions");
  const partitions = { 改签: "train", 退票: "validation", 赠票: "locked_test" };
  const roundtrip = async current => form.casesFromFile(form.fileFromCases(current));
  assert.equal(JSON.parse(await form.fileFromCases({ ...cases, partitions }).text()).version, 2);
  const imported = await roundtrip({ ...cases, partitions });
  assert.deepEqual(imported.partitions, partitions);
  const split = partitionCases(form.dataset(imported), imported.partitions, true);
  assert.equal(split.issue, "");
  assert.deepEqual(ids(split.payload.dataset), ["q1", "q2"]);
  assert.deepEqual(ids(split.payload.reserved_cases.locked_test), ["q5", "q6"]);
  const unreserved = await roundtrip(cases);
  assert.equal(unreserved.partitions, undefined);
  const incomplete = await roundtrip({ ...cases, partitions: {} });
  assert.deepEqual(incomplete.partitions, {});
  const pending = partitionCases(form.dataset(incomplete), incomplete.partitions, true);
  assert.match(pending.issue, /分区/);
  assert.equal(pending.payload.dataset, "");
  const legacy = new Blob([JSON.stringify({
    version: 1, ...cases, rows: rows.map(({ family, ...rest }) => rest),
  })]);
  assert.equal((await form.casesFromFile(legacy)).rows[0].family, "");
});

test("invalid or missing reservation metadata cannot silently become an unpartitioned file", async () => {
  for (const partitions of [undefined, null, [], { 门票: "typo" }, { A: "train", a: "locked_test" }]) {
    const file = new Blob([JSON.stringify({ ...cases, version: 2, partitions })]);
    await assert.rejects(form.casesFromFile(file), /分区/);
  }
});

test("business assessment can use one name without changing an existing project or bypassing roles", async () => {
  const { taskInput } = await load("TaskBasics");
  const base = { name: "  留言分类  ", project: " ", pid: "", canCreate: true, sameName: true };
  assert.deepEqual(taskInput(base), { name: "留言分类", new_project: "留言分类" });
  assert.deepEqual(taskInput({ ...base, project: "客服" }), { name: "留言分类", new_project: "客服" });
  assert.deepEqual(taskInput({ ...base, pid: "81", canCreate: false }), { name: "留言分类", project_id: 81 });
  assert.throws(() => taskInput({ ...base, canCreate: false }), /选择/);
  assert.throws(() => taskInput({ ...base, sameName: false }), /项目/);
  assert.throws(() => taskInput({ ...base, name: " " }), /任务名称/);
});

test("people can enter typed reference fields without composing JSON, with the same strict grade", async () => {
  const page = renderToStaticMarkup(createElement(form.CaseEditor, { cases, change: () => {} }));
  assert.match(page, /按字段填写/);
  const entered = [
    { key: "编号", type: "string", value: "001" }, { key: "人数", type: "number", value: "2" },
    { key: "退改", type: "boolean", value: "false" }, { key: "备注", type: "null", value: "" },
  ];
  const answer = form.referenceAnswer(entered);
  const example = { ...cases, rows: [{ ...rows[0], answer }] };
  assert.deepEqual(JSON.parse(form.dataset(example)).expected, { 编号: "001", 人数: 2, 退改: false, 备注: null });
  const saved = await form.casesFromFile(form.fileFromCases(example));
  assert.equal(form.dataset(saved), form.dataset(example));
  assert.throws(() => form.referenceAnswer([...entered, ...entered]), /重复/);
  assert.throws(() => form.referenceAnswer([{ key: "退改", type: "boolean", value: "" }]), /是或否/);
  for (const value of ["", "两人", "0x10", "1e400", "1e-400", "9007199254740993"]) {
    assert.throws(() => form.referenceAnswer([{ key: "人数", type: "number", value }]), /数字/);
  }
});

test("preview guidance links the first invalid case to its actual form row", () => {
  const missing = { ...rows[1], answer: "" };
  const sample = { ...cases, rows: [rows[0], missing] };
  assert.throws(() => form.dataset(sample), e => e.number === 2 && /参考答案/.test(e.message));
  const html = renderToStaticMarkup(createElement(form.CaseEditor, { cases: sample, change: () => {} }));
  assert.match(html, /data-case="2"/);
  assert.match(html, /aria-label="参考答案2"/);
});
