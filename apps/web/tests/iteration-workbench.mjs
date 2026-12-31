// Exercise the actual workbench components offline, including uncommon legacy receipt states.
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
const form = await load("EvaluationIteration");
const models = await load("PersonalModels");
const render = (component, props) => renderToStaticMarkup(createElement(component, props));
const report = { variants: ["V0", "V1", "V2"], target: "prompt", grader: "exact", run_id: "11", cases: 12 };

test("diagnosis remains available without training permissions or room for extra cases", () => {
  for (const [writable, cases] of [[false, 12], [true, 95]]) {
    const page = render(form.default, { report: { ...report, cases }, writable });
    assert.match(page, /name="variant"/);
    assert.match(page, /value="V1"/);
    assert.match(page, /value="V2"/);
    assert.doesNotMatch(page, /value="V0"|预览自动迭代|iteration-locked_test/);
  }
});

const partial = {
  status: "partial", planned_cases: 8, observed_cases: 7, planned_families: 3, observed_families: 2,
  planned_trials: 16, valid: 13, passed: 11, wrong: 2, invalid: 2, missing: 1,
  repeated_cases: 6, mixed_cases: 2, repeated_errors: 0, headroom_note: "已测题次存在错误。",
};

test("receipt coverage, invalid evidence and repeat variation stay separate", () => {
  assert.equal(typeof form.IterationDiagnosis, "function");
  const page = render(form.IterationDiagnosis, { variant: "V2", development: partial });
  for (const value of ["原稿诊断 · V2", "部分已测", "独立题 7 / 8", "题族 2 / 3", "有效题次 13 / 16",
    "答对 11 题次", "答错 2 题次", "异常 2", "缺失 1", "复答波动 2", "持续答错 0"]) assert.ok(page.includes(value), value);
});

test("unmeasured answers, one pass and a perfect score are distinct", () => {
  assert.equal(typeof form.IterationDiagnosis, "function");
  const diagnosis = development => render(form.IterationDiagnosis, { variant: "V1", development: {
    ...partial, observed_families: null, planned_families: null, repeated_cases: 0,
    mixed_cases: null, repeated_errors: null, ...development,
  } });
  const empty = diagnosis({
    status: "unmeasured", passed: null, wrong: null, valid: 0, missing: 16, invalid: 0,
    observed_cases: 0, headroom_note: "没有可核验的原稿答卷。",
  });
  assert.match(empty, /未测/);
  assert.match(empty, /题族 未知/);
  assert.doesNotMatch(empty, /答错 0|答对 0|波动 0|全对/);
  const full = diagnosis({
    status: "measured", planned_trials: 8, observed_cases: 8, valid: 8, passed: 8, wrong: 0,
    missing: 0, invalid: 0, headroom_note: "已测题次均正确。",
  });
  assert.match(full, /实测全对/);
  assert.match(full, /答错 0 题次/);
  assert.match(full, /复答波动未测/);
});

const original = { id: "expired", scope: "temporary", endpoint: "https://test.invalid/chat/completions",
  model: "text", max_tokens: 2048, token_param: "max_completion_tokens", label: "旧模型",
  input_cny: 5, output_cny: 10 };

test("only ready personal models with matching request settings are shown for reauthorization", () => {
  assert.equal(typeof models.compatibleModels, "function");
  const available = [
    { scope: "personal", label: "新标签", input_cny: 4 }, { scope: "temporary" },
    { scope: undefined }, { ready: false }, { model: "another" }, { max_tokens: 1000 },
    { token_param: "max_tokens" }, { endpoint: "https://elsewhere.invalid/chat/completions" },
  ].map((config, i) => ({ ...original, ready: true, id: String(i), ...config }));
  const choices = models.compatibleModels(original, available);
  assert.deepEqual(choices.map(p => p.id), ["0", "1"]);
  assert.deepEqual(models.compatibleModels({ ...original, scope: "site" }, available), []);
  const page = render(models.IterationAuthorization, { source: original, choices, selected: "0" });
  assert.match(page, /新标签 · 个人保存/);
  assert.match(page, /旧模型 · 单次使用/);
  assert.doesNotMatch(page, /name="secret"|elsewhere/);
  const fresh = render(models.IterationAuthorization, { source: original, choices, selected: "new" });
  assert.match(fresh, /name="secret" type="password"/);
  assert.match(fresh, /1 小时后失效/);
  assert.match(fresh, /24 小时失效/);
  assert.doesNotMatch(fresh, /name="(?:base|models|save|tokens|param)"/);
});

test("the temporary grant submits only the fixed request settings and a transient key", async t => {
  assert.equal(typeof models.addPersonal, "function");
  const data = new FormData();
  for (const field of ["models", "base", "param", "tokens", "save"]) data.set(field, "override");
  data.set("secret", "fake-local-secret");
  data.set("input", "7");
  data.set("output", "9");
  globalThis.window = { isSecureContext: true };
  t.after(() => delete globalThis.window);
  const posted = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/evaluations/automatic/personal?source_run_id=11");
    posted.push(JSON.parse(init.body));
    return Response.json([]);
  });
  await models.addPersonal(data, { source: original, runId: "11" });
  assert.deepEqual(posted, [{ label: original.label, base_url: original.endpoint,
    api_key: "fake-local-secret", models: [original.model], save: false, max_tokens: 2048,
    token_param: original.token_param, input_cny: 7, output_cny: 9 }]);
  globalThis.window.isSecureContext = false;
  await assert.rejects(models.addPersonal(data, { source: original, runId: "11" }), /HTTPS/);
  assert.equal(posted.length, 1);
});

test("the ordinary provider form still saves multiple models without any source binding", async t => {
  const data = new FormData();
  for (const [name, value] of Object.entries({ models: "m1，m2", base: "https://local.invalid/v1",
    secret: "test", save: "on", tokens: "120", param: "max_tokens" })) data.set(name, value);
  globalThis.window = { isSecureContext: true };
  t.after(() => delete globalThis.window);
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/evaluations/automatic/personal");
    assert.deepEqual(JSON.parse(init.body), { base_url: "https://local.invalid/v1",
      label: "local.invalid", models: ["m1", "m2"], api_key: "test", save: true, max_tokens: 120,
      token_param: "max_tokens", input_cny: null, output_cny: null });
    return Response.json([]);
  });
  await models.addPersonal(data);
});

for (const [engine, minimum] of [["gepa", 40], ["skillopt", 128]]) {
  test(engine + " confirmation distinguishes source receipts, training, acceptance and prices", () => {
    assert.equal(typeof form.Confirmation, "function");
    const plan = { variant: "V2", engine, model: "text", endpoint: original.endpoint, authorization: original,
      rounds: 4, counts: { train: 12, validation: 8, locked_test: 16 }, max_target_calls: 200,
      minimum_training_calls: minimum, training_target_limit: 168, acceptance_target_calls: 32,
      max_optimizer_calls: 24, max_tokens: 2048, max_optimizer_tokens: 4096,
      input_cny: 5, output_cny: 10, baseline: {
        actual_usage: { calls: 36, input: 1234, output: 567, micro_cny: 50000 },
        validation: { status: "unmeasured", planned_cases: 8 },
      },
    };
    const page = render(form.Confirmation, { plan });
    for (const value of ["原评测实耗", "36 次", "1234", "567", "¥0.050000", "训练作答最低预留 " + minimum + " 次",
      "训练作答上限 168 次", "独立验收预留 32 次", "分析与改稿上限 24 次", "作答上限 200 次",
      "2048", "4096", "验证题未测", "重试", "未设金额上限", "¥5", "¥10"]) assert.ok(page.includes(value), value);
    const unknown = render(form.Confirmation, { plan: { ...plan,
      input_cny: null, output_cny: null, baseline: { ...plan.baseline, actual_usage: null } } });
    assert.match(unknown, /估算费用未知/);
    assert.doesNotMatch(unknown, /¥0|null|undefined/);
  });
}

const billing = await load("AmountLimit");
test("yuan are exact to the last micro-unit and invalid amounts never disable the cap", () => {
  assert.deepEqual(billing.budgetInput("  "), {});
  for (const [value, units] of [["0.000001",1], ["0.000249",249], ["1.2",1200000], ["2147.483647",2147483647]]) {
    assert.deepEqual(billing.budgetInput(value), {max_micro_cny:units});
  }
  for (const value of ["0", "-1", "1e3", "1.0000001", "2147.483648", "￥.3", "NaN"]) {
    assert.throws(() => billing.budgetInput(value));
  }
});
test("stop reasons distinguish a completed schedule from blocked requests and amount overruns", () => {
  assert.match(billing.budgetReason("budget_exhausted:max_rounds"), /轮数/);
  assert.match(billing.budgetReason("budget_exhausted:max_micro_cny:search_incomplete"), /剩余金额/);
  assert.match(billing.budgetReason("budget_exhausted:max_optimizer_calls"), /改稿次数/);
  assert.match(billing.budgetReason("budget_exhausted:provider_over_reservation"), /核对账单/);
  assert.equal(billing.budgetReason("other_reason"), undefined);
});

test("only SkillOpt offers an optional per-call editor token limit", () => {
  const page = target => render(form.default, { report: { ...report, target }, writable: true });
  assert.match(page("skill"), /name="max_optimizer_tokens" min="1" max="65536"/);
  assert.doesNotMatch(page("prompt"), /name="max_optimizer_tokens"/);
});
