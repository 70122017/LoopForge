import assert from "node:assert/strict";
import { test } from "node:test";
import { resolve } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "vite";

async function component(name) {
  const { output } = await build({
    root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
    build: {
      ssr: "src/components/" + name + ".tsx", write: false,
      rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
    },
  });
  return (await import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"))).default;
}
const render = (name, props) => component(name).then(c => renderToStaticMarkup(createElement(c, props)));
const progress = { workbook: true, planned: 2, done: 0 };

test("workbook monitor shows file execution and returns to this form on failure", async () => {
  const monitor = props => render("EvaluationMonitor", { initial: { ...progress, ...props }, id: 12 });
  const running = await monitor({ stage: "workbooks", state: "running" });
  assert.match(running, /执行工作簿/);
  assert.doesNotMatch(running, /沙箱执行|模型请求|>workbooks</);
  const failed = await monitor({ stage: "failed", state: "failed" });
  assert.match(failed, /#create\/workbook/);
  assert.doesNotMatch(failed, /任务包和答卷|#create\/pack/);
});

const row = {
  id: "31011", instruction: "Write a formula.", basis: "R6 需要公式", target: "Sheet1!R6",
  protected: "Sheet1!A1", protected_ok: true, output_sha: "0".repeat(64),
  formula: {
    required: true, status: "fail", reason: "formula_missing", delivered_cells: 0, reference_cells: 1,
    probe: { status: "fail", reason: "probe_mismatch", examples: [{ cell: "R6", before: "13", after: "13" }] },
  },
  format: {
    requirements: { status: "not_applicable", checked_cells: 0, failed_cells: 0, examples: [] },
    protected: { changed_cells: 0 }, target: { changed_cells: 1 }, structure: { changes: 0 },
  },
};
const report = (changes = {}, calculator = "Calc") => {
  const deliveries = ["V1", "V2"].map(variant => ({
    ...row, ...changes, variant, official_ok: variant === "V2", trial_id: "trial" + variant,
  }));
  return render("WorkbookReport", { report: {
    run_id: "12", valid: 2, cases: 1, variants: ["V1", "V2"],
    overall: { V1: { business: { passed: 0, valid: 1 } }, V2: { business: { passed: 1, valid: 1 } } },
    assessments: { workbook: { calculator, deliveries } },
  } });
};

test("official value pass and explicit formula failure remain separate, with downloads", async () => {
  const html = await report();
  assert.match(html, /原样另存/);
  assert.match(html, /导出评测记录 · JSON/);
  assert.match(html, /XLSX 单独下载/);
  assert.match(html, /固定解题脚本/);
  assert.match(html, /data-variant="V2"[\s\S]*?通过[\s\S]*?缺少公式/);
  assert.match(html, /变动后不符/);
  assert.match(html, /Sheet1!R6/);
  assert.match(html, /\/api\/runs\/12\/evaluation\/workbooks\/trialV2/);
  assert.match(html, /\/api\/runs\/12\/evaluation\/export/);
  assert.doesNotMatch(html, /推荐换稿|继续自动迭代|定时回归|undefined/);
});

test("a disabled probe never certifies a static answer or invents a formula requirement", async () => {
  const html = await report({ formula: {
    ...row.formula, required: false, status: "not_applicable", reason: "not_required",
    probe: { status: "unverified", reason: "engine_missing" },
  } }, null);
  assert.match(html, /未要求/);
  assert.match(html, /未确认/);
  assert.match(html, /重算引擎/);
  assert.doesNotMatch(html, /缺少公式|重算通过|格式未满足|undefined/);
});

test("format failure includes the actual cell and keeps separate style drift advisory", async () => {
  const html = await report({
    protected_ok: false,
    format: {
      ...row.format,
      requirements: { status: "fail", checked_cells: 17, failed_cells: 1,
        examples: [{ sheet: "Sheet1", cell: "H11", fields: ["blank", "no_fill"] }] },
    },
  });
  assert.match(html, /格式未满足/);
  assert.match(html, /Sheet1!H11/);
  assert.match(html, /底色/);
  assert.match(html, /值有变化/);
  assert.match(html, /样式差异/);
});

test("reference and recalculated delivery values are labelled separately", async () => {
  const html = await report({ changes: [{ sheet: "Sheet1", cell: "D6", value: 120 }], calibration: { status: "verified", reason: "reference_responded",
    examples: [{cell: "R6", before: "13", after: "16"}] } });
  assert.match(html, /测试输入 · Sheet1!D6 = 120/);
  assert.match(html, /参考表重算 · R6\s+13 → 16/);
  assert.match(html, /交付表重算 · R6\s+13 → 13/);
});

test("no probe is different from an inconclusive reference check", async () => {
  const html = await report({ formula: {
    ...row.formula, required: false, status: "not_applicable", reason: "not_required",
    probe: { status: "unverified", reason: "no_probe" },
  } });
  assert.match(html, /未设变动测试/);
  assert.doesNotMatch(html, /重算未确认/);
  const unknown = await report({ formula: {
    ...row.formula, probe: { status: "unverified", reason: "unverified_reference" },
  } });
  assert.match(unknown, /缺少公式/);
  assert.match(unknown, /重算未确认，参考表无法校准/);
});

test("incomplete delivery evidence cannot be displayed as official passes", async () => {
  const html = await render("WorkbookReport", { report: {
    run_id: "12", valid: 2, assessments: { workbook: { deliveries: [row] } },
  } });
  assert.match(html, /交付记录不完整/);
  assert.doesNotMatch(html, /下载 XLSX|通过/);
});

test("workbook execution timeouts point to the actual worker, not Agent setup", async () => {
  const failed = await render("EvaluationMonitor", {
    id: 15, initial: { ...progress, state: "failed", stage: "failed", reason: "sandbox_timeout" },
  });
  assert.match(failed, /工作簿执行超时/);
  assert.doesNotMatch(failed, /所选 Agent/);
  const published = await render("EvaluationMonitor", {
    id: 15, initial: { ...progress, state: "completed", stage: "completed", variant_count: 2 },
  });
  assert.match(published, /#report\/15/);
  assert.doesNotMatch(published, /#candidates\/15/);
});
