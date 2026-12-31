// Render the existing report component in memory, without starting a server.
import assert from "node:assert/strict";
import { test } from "node:test";
import { resolve } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "vite";

const { output } = await build({
  root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
  build: {
    ssr: "src/components/SkillOptReview.tsx", write: false,
    rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
  },
});
const { default: Review, SkillOptDelivery, IterationDecision } = await import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"));
const render = comparison => renderToStaticMarkup(createElement(Review, { report: { candidate_comparison: comparison } }));
const search = { review_protocol: "official_defaults_v1", attempts: [{ round: 1, decision: "accepted" }] };
const row = { round: 1, ordinary: "draft-sha", best: "draft-sha", working: "different-sha" };

test("old reports retain the existing review", () => {
  assert.equal(render([]), "");
  assert.match(render({ search }), /逐轮修改依据/);
  assert.doesNotMatch(render({ search }), /逐轮独立验收/);
});

test("the gate score can come from an earlier cached validation, independently of final retest", () => {
  const html = render({ search: {
    ...search,
    attempts: [{ round: 4, decision: "accepted", candidate_id: 9, validation_batch: 0, final_validation_batch: 1 }],
    batches: [
      { partition: "validation", candidate_id: 2, scores: [1, 1] },
      { partition: "validation", candidate_id: 9, scores: [0, 0] },
    ],
    upstream: { final_validation_batch: 1, final_validation_reused: false },
  } });
  assert.match(html, /候选 #9 · 选稿验证 2\/2/);
  assert.match(html, /末次复验 0\/2/);
});

test("an unmeasured run still identifies equal texts, without exposing digests or inventing results", () => {
  const html = render({ assessment: {
    coverage: { status: "unmeasured", reason: "no_admission", questions: 0, repeats: 0, stability_measured: false },
    research: null, trajectory: { rounds: [row] },
  } });
  assert.match(html, /没有候选稿入选/);
  assert.equal(html.match(/正文 1 · 未测/g).length, 2);
  assert.match(html, /正文 2 · 未测/);
  assert.doesNotMatch(html, /sha|0\/0|净变化|no_admission/);
});

test("a measured zero and a missing answer remain distinct on a single pass", () => {
  const html = render({ search, assessment: {
    coverage: { status: "partial", reason: "missing_intermediate", questions: 5, repeats: 1, stability_measured: false },
    trajectory: { rounds: [{ ...row, ordinary_score: 0, best_score: 0, working_score: null }] },
    research: { final_minus: { original: { net: -1, fixed: 0, harmed: 1, critical_losses: [{}] } } },
  } });
  assert.match(html, /复答稳定性未测/);
  assert.match(html, /中间稿没有独立验收答卷/);
  assert.match(html, /正文 1 · 0\/5/);
  assert.match(html, /正文 2 · 未测/);
  assert.match(html, /净变化 -1 题次 · 修复 0 题次 · 误伤 1 题次 · 受保护项退化 1 题次/);
  assert.match(html, /逐轮修改依据/);
});

test("identical original and recommended bodies cannot establish any gains", () => {
  const html = render({ assessment: {
    selection: { snapshots: { original: row.best, final: row.best } },
    coverage: { status: "unmeasured", reason: "same_body", questions: 5, repeats: 1, stability_measured: false },
    trajectory: { rounds: [row] }, research: { final_minus: { original: null } },
  } });
  assert.match(html, /训练推荐稿与原稿正文相同/);
  assert.match(html, /同原稿 · 未测/);
  assert.doesNotMatch(html, /sha|净变化|same_body/);
});

test("scores use question attempts, and the two trajectories are shown separately", () => {
  const html = render({ assessment: {
    coverage: { status: "measured", questions: 5, repeats: 2, stability_measured: true },
    trajectory: {
      rounds: [1, 2, 3, 4].map(round => ({ ...row, round, ordinary_score: 7, best_score: 7, working_score: 8 - round, working: "sha-" + round })),
      best: { after_second: 0, continuous: false }, working: { after_second: -2, continuous: false },
    },
  } });
  assert.match(html, /正文 1 · 7\/10/);
  assert.match(html, /当时验证最佳稿 净变化 0 题次 · 连续提升 否/);
  assert.match(html, /实际工作稿 净变化 -2 题次 · 连续提升 否/);
  assert.doesNotMatch(html, /稳定性未测|sha/);
});

test("accepted edit with original still best does not imply a failed independent test", () => {
  const html = render({ assessment: {
    coverage: { status: "unmeasured", reason: "original_retained", questions: 2, repeats: 1, stability_measured: false },
    research: null, trajectory: { rounds: [row] },
  } });
  assert.match(html, /有修改被接受，验证最佳稿仍为原稿/);
  assert.doesNotMatch(html, /没有候选稿入选|0\/2|净变化/);
});

// Matched to test_iteration_attribution.py's replay of rental, official-1 → official-3.
const rental = {
  status: "measured", new_repairs: 4, restored: 6, lost_repairs: 3, new_harms: 1, unchanged: 50,
  critical_losses: [
    {case: "Q15", repeat: 1, fields: ["发运", "处理", "快线", "排队"]},
    {case: "Q20", repeat: 1, fields: ["发运", "处理", "排队"]},
    {case: "Q31", repeat: 1, fields: ["发运", "处理", "快线", "排队"]},
    {case: "Q15", repeat: 2, fields: ["发运", "处理", "快线", "排队"]},
    {case: "Q22", repeat: 2, fields: ["复查"]},
  ],
};

test("a gain on paired answers does not reverse a rejection or replace the actual parent", () => {
  const html = render({ assessment: {
    coverage: { status: "measured", questions: 32, repeats: 2, stability_measured: true },
    trajectory: { rounds: [{
      ...row, round: 3, decision: "rejected", parent_version_id: 11, proposal_version_id: 33,
      ordinary_version_id: 11, working_version_id: 34, attribution: rental,
      update_kind: "slow_update", slow_attribution: {status: "unmeasured", missing: ["proposal"]},
    }] },
  } });
  assert.match(html, /逐稿收益与交付风险/);
  assert.match(html, /普通更新.*版本 #11 → 版本 #33.*拒稿/);
  assert.match(html, /<td>4<\/td><td>6<\/td><td>3<\/td><td>1<\/td><td>50<\/td>/);
  assert.match(html, /16 项.*5 题次/);
  assert.match(html, /Q22.*第 2 遍.*复查/);
  assert.match(html, /慢更新.*版本 #11 → 版本 #34.*未测.*候选稿/);
  assert.doesNotMatch(html, /sha|复答稳定性未测/);
});

test("GEPA uses actual pool ancestry and validation batches, never fabricated gains", () => {
  const html = render({ search: {
    batches: [{partition: "validation", scores: [1, 0]}],
    attempts: [
      {round: 1, parent_index: 0, candidate_id: 27, pool_index: 1, decision: "accepted_into_pool",
       validation_batch: 0, attribution: {status: "unmeasured", missing: ["proposal"]}},
      {round: 2, parent_index: 1, candidate_id: 31, pool_index: null, attribution: {status: "same_body"}},
      {round: 3, parent_index: 1, candidate_id: 32, pool_index: null, attribution: {status: "unmeasured", missing: ["parent"]}},
      {round: 4, parent_index: 1, pool_index: null, attribution: {status: "no_proposal"}},
    ],
  } });
  assert.match(html, /原稿 → 候选 #27.*进入候选池.*1\/2/);
  assert.match(html, /候选 #27 → 候选 #31.*同文/);
  assert.match(html, /候选 #27 → 候选 #32.*拒稿.*未测.*父稿/);
  assert.match(html, /未提案/);
  assert.doesNotMatch(html, /<td>0<\/td>|连续提升|undefined/);
});

test("an unavailable intermediate draft cannot imply stable gains after round two", () => {
  const html = render({ assessment: {
    coverage: { status: "partial", reason: "missing_intermediate", questions: 6, repeats: 1, stability_measured: false },
    trajectory: { rounds: [1, 2, 3].map(round => ({
      ...row, round, attribution: {status:"no_proposal"}, update_kind: "placeholder",
    })) },
  } });
  assert.match(html, /复答稳定性未测/);
  assert.match(html, /第二轮后.*未测/);
  assert.doesNotMatch(html, /净变化 0|连续提升 是|慢更新.*工作稿|undefined/);
});

test("interrupted training keeps provisional evidence separate from a completed official choice", () => {
  const html = renderToStaticMarkup(createElement(SkillOptDelivery, {
    report: {
      candidate_comparison: { search: {selection: "skillopt.evaluate_gate:hard", training_complete: false} },
      resource_consumption: {target_calls: 10, optimizer_calls: 3, retries_included: 1, total_tokens: null},
    },
    summary: { baseline_score: 0.5, validation_winner_score: 1, validation_case_count: 4 },
    source: "", winnerId: 2, candidates: [], stop: null,
  }));
  assert.match(html, /官方选稿.*中断/);
  assert.match(html, /未完成独立验收/);
  assert.match(html, /13 次请求.*重试 1 次.*Token 未知.*费用未知/);
  assert.doesNotMatch(html, /均保留|建议采用候选/);
});

test("GEPA's selection, independent evidence and costs stay separate on a failed release", () => {
  const html = renderToStaticMarkup(createElement(IterationDecision, {
    report: { recommended_candidate_id: null,
      resource_consumption: {target_calls: 13, optimizer_calls: 1, retries_included: 0, total_tokens: 80} },
    summary: { optimizer_engine: "gepa", validation_case_count: 4, baseline_score: 0.5,
      validation_winner_score: 1, locked_test_case_count: 5, locked_test_baseline_score: 0.6,
      locked_test_candidate_score: 0.8, locked_test_passed: false,
      locked_test_regression_violations: ["字段损失"], locked_partition_role: "one_shot_acceptance_gate" },
    winnerId: 7, candidates: [],
  }));
  assert.match(html, /官方选稿.*候选 #7/);
  assert.match(html, /验证成绩.*2\/4.*4\/4/);
  assert.match(html, /独立验收.*3\/5.*4\/5.*未通过.*复答稳定性未测/);
  assert.match(html, /字段损失/);
  assert.match(html, /14 次请求.*80 Token.*费用未知/);
  assert.doesNotMatch(html, /连续提升|建议采用|¥0/);
});

test("an ungated slow update uses its own parent and never appears as a second accepted proposal", () => {
  const html = render({ search: { ...search, slow_updates: [{ round: 1, candidate_id: 14, validation_batch: 0 }],
    batches: [{partition: "validation", candidate_id: 7, scores: [1, 0]}] },
    assessment: { trajectory: { rounds: [{...row, decision: "rejected", parent_version_id: 22,
      proposal_version_id: 23, ordinary_version_id: 22, working_version_id: 24,
      attribution: {status: "same_body"}, slow_attribution: {
        status: "measured", new_repairs: 2, restored: 0, lost_repairs: 0, new_harms: 1, unchanged: 3,
        critical_losses: [],
      },
    }] } } });
  assert.match(html, /普通更新.*版本 #22 → 版本 #23.*拒稿.*同文/);
  assert.match(html, /慢更新.*版本 #22 → 版本 #24.*候选 #14.*写入工作稿.*验证 1\/2/);
  assert.match(html, /<td>2<\/td><td>0<\/td><td>0<\/td><td>1<\/td><td>3<\/td><td>0 项<\/td>/);
});

test("a priced iteration reports only its own metered input, output and estimate", () => {
  const html = renderToStaticMarkup(createElement(IterationDecision, {
    report: { resource_consumption: { target_calls: 12, optimizer_calls: 1, total_tokens: 156,
      input_tokens: 130, output_tokens: 26, estimated_micro_cny: 182 } },
    summary: { optimizer_engine: "gepa" }, candidates: [],
  }));
  assert.match(html, /156 Token.*输入 130.*输出 26.*估算费用.*¥0\.000182/);
  assert.doesNotMatch(html, /费用未知|金额上限/);
});

test("incomplete acceptance keeps the delivery decision but cannot claim observed paired scores", () => {
  for (const [engine, fault, reason] of [
    ["skillopt", "", "incomplete_acceptance"], ["gepa", "锁定验收的基线执行不完整"],
    ["gepa", "locked test case 9 execution failed: error"],
  ]) {
    const html = renderToStaticMarkup(createElement(IterationDecision, {
      report: { candidate_comparison: { assessment: { coverage: {reason} } } },
      summary: { optimizer_engine: engine, locked_test_passed: false, locked_test_case_count: 6,
        locked_test_baseline_score: 0.5, locked_test_candidate_score: 1, locked_test_constraint_violations: [fault],
        locked_partition_role: "one_shot_acceptance_gate" }, winnerId: 3, candidates: [],
    }));
    assert.match(html, /独立验收.*答卷不完整.*未通过/);
    assert.doesNotMatch(html, /3\/6|6\/6|各测一遍/);
  }
});

test("delivery keeps hidden, out-of-scope and unmeasurable risks distinct from zero", () => {
  const rules = ["多收", "少收"].map((name, i) => ({
    name, field: "费用", priority: "critical", kind: i ? "low" : "high", where: "处理", equals: '"通过"',
  }));
  const pending = render({ business_risk: { status: "unmeasured", rules, critical_fields: [] } });
  assert.match(pending, /未测/);
  assert.doesNotMatch(pending, /误伤 0/);
  const completed = render({ business_risk: {
    status: "measured", candidate_id: 7, rules, critical_fields: [],
    pairs: [{ position: 1, before: false, after: false, protected: ["#keys"], critical: [], hits: [] }],
    risks: [{name:"多收", applicable: 0}, {name:"少收", applicable: 1, unmeasured: 1}],
    fixed: 0, harmed: 0, protected_losses: 1, critical_losses: null,
  } });
  for (const label of ["无适用题", "未测", "整题误伤 0 题", "关键字段损失 未指定", "受保护项损失 1 题", "字段集合"])
    assert.ok(completed.includes(label), label);
});

test("SkillOpt reports the official request, user limit and sent limit when recorded", () => {
  const calls = [{ stage: "analyst", output_limits: { requested: 16384, authorized: 2048, effective: 1024 } }];
  const html = render({ search: { ...search, attempts: [{ ...search.attempts[0], calls }] } });
  assert.match(html, /官方请求 16384 · 授权 2048 · 实际发送 1024/);
  assert.doesNotMatch(render({ search }), /官方请求/);
});
