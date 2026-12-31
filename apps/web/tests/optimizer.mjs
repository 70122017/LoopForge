// Compile the real form helpers and HTTP client in memory. No network or server.
import assert from "node:assert/strict";
import { resolve } from "node:path";
import { test } from "node:test";
import { build } from "vite";

async function load(name) {
  const { output } = await build({
    root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
    build: {
      ssr: "src/hooks/" + name + ".ts", write: false,
      rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
    },
  });
  return import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"));
}
const { singleOptimizer, gepaTargets } = await load("optimizer");
const { api } = await load("useApi");

function stub(t, capabilities) {
  const posted = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    if (path === "/api/optimization/optimizers") return Response.json(capabilities);
    assert.equal(path, "/api/optimization/run");
    posted.push(JSON.parse(options.body));
    return Response.json({ run_id: 7 });
  });
  return posted;
}

const cases = ["train", "validation", "locked_test"].map(partition => ({ partition }));
const limits = {max_target_calls: 221, max_optimizer_calls: 6};
const supported = {
  selection: ["pareto", "current_best"], skillopt: "0.2.0", skillopt_review_v1: true,
  skillopt_official_defaults: true, single_partitioned_run: true, skill_body_only: true,
};

for (const choice of ["legacy", "pareto", "current_best", "skillopt"]) {
  test("partitioned " + choice + " sends one job with immediate acceptance", async t => {
    const posted = stub(t, supported);
    await api.runOptimization({
      artifact_type: choice === "skillopt" ? "skill" : "prompt",
      test_cases: cases, optimizer: singleOptimizer(choice, limits, ["keep"]),
    });
    assert.equal(posted.length, 1);
    const { optimizer } = posted[0];
    assert.equal(optimizer.defer_locked, undefined);
    assert.equal(optimizer.acceptance_budget, undefined);
    if (choice === "skillopt") {
      assert.deepEqual(optimizer, { engine: "skillopt", protected_text: ["keep"] });
    } else {
      assert.equal(optimizer.engine, choice === "legacy" ? "legacy" : "gepa");
      assert.equal(optimizer.selection, choice === "legacy" ? undefined : choice);
      assert.equal(optimizer.max_target_calls, 221);
      assert.equal(optimizer.max_optimizer_calls, 6);
    }
  });
}

test("ordinary tasks keep their chosen engine and legacy keeps its original request", () => {
  assert.equal(singleOptimizer("legacy", undefined, []), undefined);
  assert.deepEqual(singleOptimizer("pareto", undefined, []), {engine: "gepa", selection: "pareto"});
});

test("GEPA budget includes baseline, parent, child, validation and paired acceptance", () => {
  assert.deepEqual(gepaTargets(24, 12, 60, 4), {minimum: 150, full: 204});
  assert.equal(gepaTargets(3, 1, 92, 2).minimum, 192);
  assert.deepEqual(gepaTargets(1, 2, 3, 2), {minimum: 12, full: 16});
});

test("older servers cannot silently run a cohort or send the Skill header", async t => {
  const posted = stub(t, {...supported, single_partitioned_run: false, skill_body_only: false});
  await assert.rejects(api.runOptimization({ artifact_type: "prompt", test_cases: cases,
    optimizer: singleOptimizer("pareto", limits, []) }), /单独验收/);
  await assert.rejects(api.runOptimization({ artifact_type: "skill", test_cases: [],
    optimizer: singleOptimizer("skillopt", undefined, []) }), /文件头/);
  assert.equal(posted.length, 0);
});
