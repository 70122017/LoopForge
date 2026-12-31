import assert from "node:assert/strict";
import { resolve } from "node:path";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "vite";

async function render(name, props) {
  const { output } = await build({
    root: resolve(import.meta.dirname, ".."), configFile: false, envFile: false, logLevel: "error",
    plugins: [{
      name: "local-task-editor",
      transform(src, id) {
        if (id.endsWith("/RunPicker.tsx")) return "export const rememberRun = () => {};";
        if (id.endsWith("/Access.tsx"))
          return "export const useIdentity=()=>({user:{can_create:true}}), writable=()=>true;";
      },
    }],
    build: {
      ssr: "src/components/" + name + ".tsx", write: false,
      rollupOptions: { output: { paths: id => import.meta.resolve(id) } },
    },
  });
  const { default: Component } = await import("data:text/javascript;base64," + Buffer.from(output[0].code).toString("base64"));
  return renderToStaticMarkup(createElement(Component, props));
}

test("Agent execution is available beside the old pack modes with a direct archive link", async () => {
  const html = await render("EvaluationForm");
  for (const label of ["导入答卷", "脚本模拟", "执行与恢复", "DeepSeek 在线实测", "#report/p3-agent-execution-01"])
    assert.ok(html.includes(label), label);
});

test("Agent recovery configuration is isolated from online credentials and answer imports", async () => {
  globalThis.window = { location: { hash: "#create/pack/agent_execution" } };
  try {
    const html = await render("EvaluationForm");
    for (const label of ["载入图书调拨示例", "fixture.jsonl", "probes.jsonl", "预览评测计划", "不调用模型"])
      assert.ok(html.includes(label), label);
    assert.doesNotMatch(html, /执行口令|SKILL.v2.md|checks.yaml|单份 Skill 四组评测|Agent 执行框架|type="password"/);
  } finally {
    delete globalThis.window;
  }
});

test("Agent monitor distinguishes scripted sandbox execution from model and file-only runs", async () => {
  const monitor = props => render("EvaluationMonitor", {
    id: 15, initial: { agent_execution: true, planned: 8, done: 0, ...props },
  });
  const running = await monitor({ stage: "validating", state: "running" });
  assert.match(running, /执行与恢复/);
  assert.match(running, /沙箱执行/);
  assert.doesNotMatch(running, /工作簿|模型直接作答|原稿沙箱|模型请求/);
  const failed = await monitor({ stage: "failed", state: "failed" });
  assert.match(failed, /#create\/pack\/agent_execution/);
  assert.doesNotMatch(failed, /任务包和答卷|#report/);
  const done = await monitor({ stage: "completed", state: "completed", done: 8 });
  assert.match(done, /#report\/15/);
  assert.doesNotMatch(done, /#candidates/);
});
