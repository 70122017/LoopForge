// Run against a fresh SQLite database and the production build. No model or user profile.
import assert from "node:assert/strict";
import { spawn, execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync, mkdtempSync, rmSync, existsSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { setTimeout as wait } from "node:timers/promises";
import { once } from "node:events";
import { createInterface } from "node:readline";

const root = resolve(import.meta.dirname, "../../..");
const chrome = process.env.CHROME_BIN || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const python = join(root, ".venv/bin/python");
for (const name of [chrome, python, join(root, "apps/web/dist/index.html")])
  assert.ok(existsSync(name), name);
const dir = mkdtempSync(join(tmpdir(), "loopforge-web-"));
const firstUse = process.argv.includes("--first-use");
const businessCycle = process.argv.includes("--business-cycle");
const iteration = process.argv.includes("--iteration");
const workbook = process.argv.includes("--workbook");
const agentExecution = process.argv.includes("--agent-execution");
const automatic = agentExecution || workbook || iteration || businessCycle || firstUse || process.argv.includes("--automatic");
const localMode = agentExecution || workbook || iteration || businessCycle || firstUse || process.argv.includes("--local-workspace");
const testModels = iteration || businessCycle || firstUse || process.argv.includes("--multi-api");
// An employee starts from the empty dashboard with a single prompt and six examples.
// Each row contains a local reference followed by two independent scripted responses.
const delivery = [
  ["普通订单", "牛奶实付 50 元", "免运费", "收运费", "免运费"],
  ["普通订单", "水果实付 49 元", "收运费", "收运费", "收运费"],
  ["优惠券", "原价 60 元，用券后实付 50 元", "免运费", "收运费", "免运费"],
  ["优惠券", "原价 58 元，用券后实付 48 元", "收运费", "收运费", "收运费"],
  ["拼单", "两人合付 30 元和 20 元", "免运费", "收运费", "免运费"],
  ["拼单", "三人合付 12 元、18 元、15 元", "收运费", "收运费", "收运费"],
];
const deliveryPrompt = "社区超市实付超过 50 元免运费。只回答免运费或收运费。";
// All outcomes below are scripted. The editor never sees these independent cases.
const holdouts = {
  prompt: [
    ["退回", "应收五箱，签收五箱后原车退回一箱。", 4, "短少"],
    ["赠品", "应收三箱，收到三箱正品和一箱不计入订单的赠品。", 3, "齐全"],
    ["复扫", "应收六箱，扫码六次，其中两次为同箱重复扫码。", 4, "短少"],
    ["换算", "应收八箱，收到两托，每托四箱。", 8, "齐全"],
  ],
  skill: [
    ["破损", "应收四箱，其中两箱破损拒收，其余完好入库。", 2, "短少"],
    ["借调", "应收七箱，入库七箱后借调一箱到外仓。", 7, "齐全"],
    ["错发", "应收六箱甲货，来货六箱，其中一箱为乙货。", 5, "短少"],
    ["修订", "原订单五箱，改为三箱后收齐。", 3, "齐全"],
  ],
};
const simulated = Object.fromEntries(Object.values(holdouts).flat().map(([, text, n, status]) =>
  [text, { 数量: n, 状态: status }]));
// Fictional ticket policy. Keep the spreadsheet references separate from scripted replies.
// Input, expected fee, original fee, second draft fee, GEPA fee. Refusals are outside the risk rule.
const theatre = [
  ["d1", "单票", "开发", "早场单票 100 元", 10, 15, 10, 10],
  ["d2", "单票", "开发", "夜场单票 200 元", 20, 20, 15, 20],
  ["v1", "家庭套票", "验证", "双人套票 300 元", 30, 15, 30, 30],
  ["v2", "家庭套票", "验证", "三人套票 450 元", 45, 15, 45, 45],
  ["t1", "联票", "独立验收", "原价联票 400 元", 40, 15, 40, 40],
  ["t2", "联票", "独立验收", "折后联票 120 元", 12, 12, 20, 20],
  ["t3", "包厢", "独立验收", "包厢合计 800 元", 80, 80, 60, 60],
  ["t4", "过期", "独立验收", "过期票 150 元", 0, 0, 15, 15],
];
const theatrePrompt = "审核剧院改签，过期拒签，其他受理，返回处理与手续费。";
const theatreEdit = theatrePrompt + "按实付总价计算百分之十。";
// Count actual calls at the replaced boundary. Never log credentials or request bodies.
const stubCalls = join(dir, "stub-calls.txt");
const calls = () => existsSync(stubCalls) ? readFileSync(stubCalls, "utf8").trim().split("\n") : [];
const env = {
  ...(testModels ? {
    LOOPFORGE_EVAL_APIS:JSON.stringify(["one","two"].map(id=>({id,label:"本地替身 "+id,model:id,endpoint:"https://"+id+".invalid/v1/chat/completions",input_cny:1,output_cny:2,key_env:"STUB_KEY"}))),
    STUB_KEY:"offline-only",LOOPFORGE_EVAL_LIVE_TOKEN:"test-confirm",
  }:{}),
  HOME: dir,
  ...(localMode ? {LOOPFORGE_LOCAL_WORKSPACE:"1"} : {}),
  PATH: process.env.PATH,
  LOOPFORGE_DATABASE_URL: "sqlite:///" + join(dir, "test.db"),
  LOOPFORGE_SERVE_WEB: "1",
  LOOPFORGE_EVAL_REVIEWERS: JSON.stringify(businessCycle || firstUse ? {} : { 复核员: { token: "browser-only", projects: [1, 2, 3, 4] } }),
  ...(!automatic ? { LOOPFORGE_EVAL_AUTOSTART: "0" } : {}),
};
execFileSync(
  python,
  [
    "-B",
    "-c",
    `
from apps.api.app.accounts import bootstrap
from apps.api.app.core.database import Base,SessionLocal,engine
Base.metadata.create_all(engine)
with SessionLocal() as db:
    bootstrap(db,'复核员','local-review-only')
`,
  ],
  { cwd: root, env },
);
const api = spawn(
  python,
  testModels ? ["-B",
    "-c",
    `import json, uvicorn
from apps.api.app import evaluation_text as text
from apps.api.app.main import app
repeats = {}
def stub(api,data):
    assert api.endpoint.endswith(".invalid/v1/chat/completions")
    if ${firstUse ? "True" : "False"}:
        cases = ${JSON.stringify(delivery.map(([,input,,...responses], i) => [i, input, ...responses]))}
        user = data["messages"][-1]["content"]
        system = data["messages"][0]["content"]
        if "development_progress" in user:
            assert not any(text in user+system for _,text,*_ in cases[2:])
            key = "edit"
            answer = chr(96)*3+"\\n社区超市实付满 50 元（含）免运费。只回答免运费或收运费。\\n"+chr(96)*3
        else:
            key, _, original, edited = next(row for row in cases if row[1] in user)
            answer = edited if "满 50 元（含）" in system else original
    elif ${businessCycle ? "True" : "False"}:
        cases = ${JSON.stringify(theatre.map(([id,,,text,,...fees]) => [id,text,...fees]))}
        user = data["messages"][-1]["content"]
        system = data["messages"][0]["content"]
        if "development_progress" in user:
            assert not any(text in system+user for key,text,*_ in cases if not key.startswith("d"))
            assert all(value in user for value in ("改签多收", "改签少收", "business_risks"))
            key = "edit"
            answer = chr(96)*3+"\\n"+${JSON.stringify(theatreEdit)}+"\\n"+chr(96)*3
        else:
            key, text, before, second, edited = next(row for row in cases if row[1] in user)
            fee = edited if "按实付总价" in system else second if "百分之十" in system else before
            answer = json.dumps({"处理":"拒签" if "过期" in text and not fee else "受理",
                                 "手续费":fee}, ensure_ascii=False)
    if ${firstUse || businessCycle ? "True" : "False"}:
        with open(${JSON.stringify(stubCalls)}, "a") as audit:
            print(key, file=audit)
        return {"choices":[{"message":{"content":answer},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}
    return answer_for(data, api.id)
def answer_for(data, route):
    if ${iteration ? "True" : "False"}:
        with open(${JSON.stringify(stubCalls)}, "a") as audit:
            print(route, file=audit)
    user = data["messages"][-1]["content"]
    system = data["messages"][0]["content"]
    correct = ("实收" in system) == (route!="two")
    if "分批复检" in system:
        repeats[route] = repeats.get(route,0) + 1
        correct = repeats[route] == 2
    scripted = ${JSON.stringify(simulated)}
    if "development_progress" in user or "Trajectories" in user or "## Previous" in user:
        assert not any(key in user for key in scripted) and "应到五箱，实到四箱" not in user
        if route == "renewed":
            assert data["max_tokens"] == 2048
    expected = next((value for key,value in scripted.items() if key in user), {"数量":4,"状态":"短少"})
    answer = json.dumps(expected, ensure_ascii=False) if correct else '{}'
    if "## Previous Optimizer Meta Skill" in user:
        answer = json.dumps({"meta_skill_content":"保留数量规则"})
    elif "## Previous Slow Update Guidance" in user:
        answer = json.dumps({"slow_update_content":"按实收数量作答，核对状态。"})
    elif "Failed Trajectories" in user:
        answer = json.dumps({"patch":{"edits":[{"op":"append","content":"取实收数量。"}]}})
    elif "Successful Trajectories" in user:
        answer = json.dumps({"patch":{"edits":[]}})
    elif "development_progress" in user:
        answer = chr(96)*3+"\\n取实收数量，核对状态。\\n"+chr(96)*3
    return {"choices":[{"message":{"content":answer},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}
def personal_stub(url,key,data=None,*,on_dispatch=None):
    assert url.startswith("https://mine.invalid/v1/")
    if data and data["model"] == "own-iteration":
        route = {"browser-source-only":"source","browser-iteration-only":"renewed"}[key]
        if on_dispatch is not None:
            on_dispatch(data["messages"][-1]["content"])
        return answer_for(data,route)
    assert key == "browser-test-personal"
    if data is None:
        return {"data":[{"id":"own-a"}]}
    assert data["model"] in ("own-a","own-b")
    return {"choices":[{"message":{"content":"{}"}}],"usage":{"prompt_tokens":10,"completion_tokens":2}}
text.personal.exchange=personal_stub
text.send=stub
uvicorn.run(app,host="127.0.0.1",port=0)`
  ] : ["-B", "-m", "uvicorn", "apps.api.app.main:app", "--host", "127.0.0.1", "--port", "0"],
  { cwd: root, env },
);
api.stdout.resume();
const browser = spawn(
  chrome,
  [
    "--headless=new",
    "--use-mock-keychain",
    "--disable-gpu",
    "--no-first-run",
    "--disable-background-networking",
    "--no-default-browser-check",
    "--disable-sync",
    "--user-data-dir=" + join(dir, "profile"),
    "--remote-debugging-pipe",
  ],
  {
    stdio: ["ignore", "ignore", "ignore", "pipe", "pipe"],
    ...(agentExecution ? { env: { HOME: dir, PATH: process.env.PATH } } : {}),
  },
);
let worker;
async function stop() {
  await Promise.all(
    [browser, api, worker].map(async (child) => {
      if (child && child.exitCode === null && child.signalCode === null) {
        const closed = once(child, "exit");
        child.kill();
        await closed;
      }
    }),
  );
  rmSync(dir, { recursive: true, force: true, maxRetries: 3 });
}
const timeout = setTimeout(async () => {
  console.error("Offline browser check timed out");
  await stop();
  process.exit(1);
}, 660000);

// Node speaks to this isolated Chrome over a private pipe. No debugging port.
let sessionId,
  sequence = 0,
  buffer = "";
const pending = new Map(),
  errors = [];
function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    pending.set(id, { resolve, reject });
    browser.stdio[3].write(JSON.stringify({ method, params, sessionId, id }) + "\0");
  });
}
browser.stdio[4].setEncoding("utf8").on("data", (chunk) => {
  buffer += chunk;
  while (buffer.includes("\0")) {
    const i = buffer.indexOf("\0"),
      message = JSON.parse(buffer.slice(0, i));
    buffer = buffer.slice(i + 1);
    if (message.method === "Page.javascriptDialogOpening")
      void send("Page.handleJavaScriptDialog", { accept: true });
    if (message.method === "Runtime.exceptionThrown") errors.push(message.params.exceptionDetails.text);
    const promise = pending.get(message.id);
    if (!promise) continue;
    pending.delete(message.id);
    if (message.error) promise.reject(Error(message.error.message));
    else promise.resolve(message.result);
  }
});
async function js(expression) {
  const reply = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
  assert.ok(!reply.exceptionDetails, reply.exceptionDetails?.exception?.description);
  return reply.result.value;
}
async function until(condition, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    assert.deepEqual(errors, []);
    if (await js(condition)) return;
    await wait(100);
  }
  console.error(await js("document.body.innerText.slice(-350)"));
  throw Error("Missing " + condition);
}
const shows = (text, timeoutMs) =>
  until("document.body?.innerText.includes(" + JSON.stringify(text) + ")", timeoutMs);
const click = (text) =>
  js(
    `[...document.querySelectorAll("button,a")].find(e=>e.innerText.includes(${JSON.stringify(text)})).click()`,
  );
const go = (hash) => js("location.hash=" + JSON.stringify(hash));
async function checkJob(simulate) {
  await go("create/pack");
  await shows("载入示例任务");
  await click("载入示例任务");
  await shows("checks.yaml");
  const pi = simulate && process.argv.includes("--pi");
  if (pi) await fill('[aria-label="Agent 执行框架"]', "pi");
  if (!simulate) {
    const projects = "(async()=>JSON.stringify(await (await fetch('/api/projects')).json()))()";
    const initial = await js(projects);
    await click("dataset.jsonl");
    const field = "fieldset textarea.ev-editor";
    const dataset = await js("document.querySelector('fieldset textarea.ev-editor').value");
    await fill(field, dataset.replace('"expected"', '"expect"'));
    await click("预览评测计划");
    await shows("dataset.jsonl 第 1 行");
    await shows("expected");
    assert.equal(await js(projects), initial);
    await click("恢复上一份草稿");
    await click("dataset.jsonl");
    assert.equal(await js("document.querySelector('fieldset textarea.ev-editor').value"), dataset);
    console.log("Invalid first row identified without creating a project");
  }
  await click("预览评测计划");
  await shows("确认并创建评测");
  await shows("外部请求 0");
  if (pi) await shows("Pi 1.10.0 · 配置模型");
  if (!simulate) {
    const fixture = await js("document.querySelector('#ev-confirm textarea[aria-label=执行证据]').value");
    const answers = new Map(
      fixture
        .trim()
        .split("\n")
        .map((l) => {
          const a = JSON.parse(l);
          return [a.case, a.answer];
        }),
    );
    await click("导入答卷");
    await until("!document.querySelector('#ev-confirm')");
    await click("预览评测计划");
    await shows("确认并创建评测");
    const template = await js(
      "decodeURIComponent(document.querySelector('[download*=template]').href.split(',')[1])",
    );
    const rows = template.split("\n").map((line) => {
      const item = JSON.parse(line);
      return JSON.stringify({ ...item, answer: answers.get(item.case) });
    });
    assert.equal(rows.length, 32);
    async function submit(data) {
      await js(`(()=>{const node=document.querySelector('#ev-confirm textarea[aria-label=执行证据]');
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set.call(node,${JSON.stringify(data.join("\n"))});
        node.dispatchEvent(new Event("input",{bubbles:true}));})()`);
      await click("确认并创建评测");
    }
    await submit(rows.slice(1));
    await shows("目前有 31 行");
    await submit([...rows.slice(1), rows[1]]);
    await shows("重复或与计划不符");
    await submit(rows);
  } else await click("确认并创建评测");
  if (!automatic) await shows("等待独立 worker");
  else await until("location.hash.startsWith('#monitor/')");
  const hash = await js("location.hash");
  assert.match(hash, /^#monitor\/\d+$/);
  if (!automatic) {
    worker = spawn(python, ["-B", "-m", "apps.worker.evaluations", "--once"], {
      cwd: root,
      env,
      stdio: "inherit",
    });
    assert.equal((await once(worker, "exit"))[0], 0);
  }
  await shows("已发布 32 / 32", 300000);
  await shows(simulate ? "阶段记录 · 5 条" : "阶段记录 · 4 条");
  await send("Page.reload");
  await until("document.readyState==='complete' && document.querySelector('.ev-progress')!=null");
  await shows("查看评测报告", 300000);
  await click("查看评测报告");
  await shows("32 / 32");
  await shows("4 / 8");
  if (pi) {
    await shows("Pi 1.10.0 · 无外部模型调用");
    const result = await openArchive('a[href$="/export"]');
    assert.equal(result.report.framework.pi, "1.10.0");
    assert.equal(result.report.offline.external_calls, 0);
    const files = result.trials.filter(t => t.execution);
    assert.equal(files.length, 16);
    assert.ok(files.every(t => t.execution.readback === "verified" && t.delivery.status === "full_match"));
    assert.equal(files.filter(t => t.route?.loads).length, 4);
    console.log("Pi via SkillEvaluator + Harbor, 16 verified file deliveries and 4 Skill loads");
  }
  // openArchive returns the parsed export before the report has rendered again.
  await until("!!document.querySelector('#trial-table tbody button')");
  assert.equal(await js("document.querySelectorAll('.ev-bars small').length"), 4);
  await js("document.querySelector('#trial-table tbody button').click()");
  await until("document.querySelectorAll('dialog select option').length===4");
  await js(
    "const peer=document.querySelector('dialog select');peer.value=peer.options[3].value;peer.dispatchEvent(new Event('change',{bubbles:true}))",
  );
  await until("document.querySelectorAll('dialog article').length===2");
  await click("关闭");
  await click("对比分组");
  await shows("配对题次");
  await shows("没有符合条件的判分变化");
  console.log(hash, simulate ? "simulation" : "imported", "32/32, passed");
}
async function fill(selector, value) {
  await js(
    `(()=>{const n=document.querySelector(${JSON.stringify(selector)}); Object.getOwnPropertyDescriptor(Object.getPrototypeOf(n),"value").set.call(n,${JSON.stringify(value)});n.dispatchEvent(new Event(n.tagName==="SELECT"?"change":"input",{bubbles:true}));})()`,
  );
  await wait(80);
}
async function openArchive(link) {
  const file = join(dir, "transfer.json");
  const body = await js(
    `(async()=>{const r=await fetch(document.querySelector('${link}').href);return r.text()})()`,
  );
  writeFileSync(file, body);
  await go("report/archive");
  await until("!!document.querySelector('.review input[type=file]:enabled')");
  const { root: dom } = await send("DOM.getDocument");
  const { nodeId } = await send("DOM.querySelector", {
    nodeId: dom.nodeId,
    selector: ".review input[type=file]",
  });
  if (link.includes("selection")) {
    const copy = JSON.parse(body);
    copy.trials[0].passed = !copy.trials[0].passed;
    const bad = join(dir, "tampered.json");
    writeFileSync(bad, JSON.stringify(copy));
    await send("DOM.setFileInputFiles", { nodeId, files: [bad] });
    await shows("文件与原站回执不一致");
    assert.equal(await js("document.body.innerText.includes('打开已核对')"), false);
    copy.trials.pop();
    writeFileSync(bad, JSON.stringify(copy));
    await send("DOM.setFileInputFiles", { nodeId, files: [bad] });
    await shows("归档题次缺失");
    console.log("Tampered and incomplete exports rejected as trusted results");
  }
  await send("DOM.setFileInputFiles", { nodeId, files: [file] });
  await shows("已与原站回执逐项核对一致");
  await click("打开已核对");
  return JSON.parse(body);
}
async function checkScopes() {
  await go("candidates/p2-reliability-02");
  await shows("配对题次");
  await fill(".ev-filters label:first-child select", "airing");
  await fill(".ev-filters label:nth-child(3) select", "D");
  await shows("字段修复 0，受损 6");
  await click("整题误伤");
  await until("location.hash.includes('flag=harm')");
  const hash = await js("location.hash");
  assert.ok(hash.includes("skill_arm=D") && hash.includes("airing"));
  await send("Page.reload");
  await wait(450);
  await shows("导出当前对比 · 12 对 / 24 题次");
  await shows("字段修复 0，受损 6");
  await click("查看完整报告");
  await shows("逐题证据 · 72");
  await fill("[aria-label=业务得分]", "false");
  await until("location.hash.includes('trial_passed=false')");
  await send("Page.reload");
  await wait(450);
  await until("document.querySelector('[aria-label=业务得分]')?.value==='false'");
  await click("清除筛选");
  await until("document.querySelector('#trial-table h3').innerText.includes('72')");
  await click("对比分组");
  await shows("字段修复 0，受损 6");
  await until("location.hash.includes('flag=harm')");
  const scoped = await openArchive('a[href*="/selection"]');
  assert.equal(scoped.trials.length, 24);
  await shows("字段修复 0，受损 6");
  await until("document.querySelectorAll('tbody tr').length===2");
  await js("document.querySelector('[aria-label=互换组别]').click()");
  await shows("字段修复 6，受损 0");
  await click("查看完整报告");
  await shows("逐题证据 · 72");
  await click("对比分组");
  await shows("字段修复 6，受损 0");
  await click("查看完整报告");
  await shows("逐题证据 · 72");
  await fill("[aria-label=汇总范围]", "positive/in_scope");
  await until("location.hash.includes('positive')");
  await click("对比分组");
  await shows("触发范围只用于报告汇总");
  await until("location.hash.includes('before=checked')");
  await click("查看完整报告");
  await until("document.querySelector('[aria-label=汇总范围]')?.value==='positive/in_scope'");
  await go("monitor/999");
  await shows("找不到运行 #999");
  console.log("Scoped link, refresh, return, export, reimport and unknown run passed");
}
async function uploadSheet(kind, rows, selector) {
  const filename = join(dir, kind + ".xlsx");
  execFileSync(
    python,
    [
      "-B",
      "-c",
      `import json, sys
from openpyxl import Workbook
book=Workbook()
for row in json.load(sys.stdin):
    book.active.append(row)
book.save(sys.argv[1])`,
      filename,
    ],
    { cwd: root, env, input: JSON.stringify(rows) },
  );
  const { root: dom } = await send("DOM.getDocument");
  const { nodeId } = await send("DOM.querySelector", {
    nodeId: dom.nodeId,
    selector,
  });
  await send("DOM.setFileInputFiles", { nodeId, files: [filename] });
}
async function uploadExcel(kind, values) {
  await uploadSheet(kind, values.split(/\r?\n/).map(line => line.split("\t")), "[aria-label=xlsx-" + kind + "]");
  await until(
    "document.querySelector('[aria-label=" +
      (kind === "answers" ? "批量粘贴" : "粘贴题单") +
      "]').value===" +
      JSON.stringify(values),
  );
}
async function checkVersions(sim) {
  await go("create/pack");
  await shows("载入示例任务");
  await click("载入示例任务");
  await shows("checks.yaml");
  const first = await js("document.querySelector('fieldset textarea.ev-editor').value");
  if (!sim) await click("导入答卷");
  await click("两版 Skill 同题对比");
  await click("SKILL.v2.md");
  await fill("fieldset textarea.ev-editor", first + "\n二版复核打样");
  await click("预览评测计划");
  await shows("确认并创建评测");
  await js("document.querySelector('.ev-grid summary').click()");
  if (!sim) {
    const data = await js(
      "decodeURIComponent(document.querySelector('[download*=template]').href.split(',')[1])",
    );
    const values = data
      .split("\n")
      .map(JSON.parse)
      .reverse()
      .map((r) =>
        [
          r.case,
          r.candidate,
          r.repeat,
          r.case === "log-04" && r.candidate === "V2" ? '{"合计箱数":43}' : "{}",
        ].join("\t"),
      )
      .join("\n");
    await js("document.querySelector('.ev-grid details summary').click()");
    await fill("[aria-label=批量粘贴]", values + "\n" + values.split("\n")[0]);
    await click("核对并填入");
    await shows("第 17 行列数不对、重复或缺少答卷");
    await uploadExcel("answers", "题号\t组别\t遍次\t答卷\n" + values);
    await click("核对并填入");
    await shows("已填 16 / 16");
    const before = await js("document.querySelector('[aria-label=执行证据]').value");
    await fill("fieldset textarea.ev-editor", "改动");
    await click("恢复上一份草稿");
    await click("预览评测计划");
    await shows("确认并创建评测");
    assert.equal(await js("document.querySelector('[aria-label=执行证据]').value"), before);
    await send("Page.reload");
    await wait(450);
    await shows("SKILL.v2.md");
    await click("预览评测计划");
    await shows("确认并创建评测");
    assert.equal(await js("document.querySelector('[aria-label=执行证据]').value"), before);
  } else {
    for (let i = 1; i <= 8; i++) {
      await fill('[aria-label="加载 ' + i + '"]', "true");
      await fill('[aria-label="答卷 ' + i + '"]', i === 8 ? '{"合计箱数":43}' : '{"合计箱数":44}');
    }
    await shows("已填 8 / 8");
  }
  await click("确认并创建评测");
  if (!automatic) await shows("等待独立");
  if (!automatic) {
    worker = spawn(python, ["-B", "-m", "apps.worker.evaluations", "--once"], {
      cwd: root,
      env,
      stdio: "inherit",
    });
    assert.equal((await once(worker, "exit"))[0], 0);
  }
  await shows("查看评测报告", 300000);
  await click("查看评测报告");
  await shows("16 / 16");
  if (!sim) {
    await js("document.querySelector('.ev-approval summary').click()");
    await fill(".ev-approval input", "browser-only");
    await click("核对版本与审批记录");
    await shows("审批人 复核员");
    await fill(".ev-approval select", "hold");
    await fill(".ev-approval textarea", "检查后再决定");
    await click("提交审批意见");
    await shows("已追加审批记录");
    await send("Page.reload");
    await wait(450);
    await shows("版本审批");
    await js("document.querySelector('.ev-approval summary').click()");
    assert.equal(await js("document.querySelector('.ev-approval input').value"), "");
    await fill(".ev-approval input", "browser-only");
    await click("核对版本与审批记录");
    await shows("检查后再决定");
    console.log("Approval persisted, token cleared, report retained");
  }
  await click("对比分组");
  await shows("当前对比 · 8 对");
  assert.equal(await js("document.querySelector('.ev-options div:nth-child(2) b').innerText"), "2");
  await click("并排查看");
  await until("document.querySelectorAll('dialog article').length===2");
  if (sim) await shows("工具顺序");
  await click("关闭");
  console.log(
    sim ? "Scripted delivery" : "Imported answers",
    "two Skill versions, 8 pairs and 2 fixes passed",
  );
}

async function checkRegression() {
  await go("report/1");
  await shows("设置定时回归");
  await click("设置定时回归");
  await shows("创建回归计划");
  await fill("[aria-label=回归周期]", "custom");
  await fill("[aria-label=间隔分钟数]", "1");
  await fill("[aria-label=首次执行]", "now");
  await click("创建回归计划");
  await shows("暂停计划");
  if (!automatic) {
    worker = spawn(python, ["-B", "-m", "apps.worker.evaluations", "--once"], {
      cwd: root,
      env,
      stdio: "inherit",
    });
    assert.equal((await once(worker, "exit"))[0], 0);
  }
  await shows("32 个配对题次", 60000);
  await shows("误伤 0");
  await shows("整题、字段和可核对的执行与交付记录均未变化");
  if (automatic && process.argv.includes("--schedule-cycle")) {
    await shows("第 2 次回归 · 已完成", 90000);
    await click("上一次");
    await shows("第 1 次回归 · 已完成");
    await click("下一次");
    await shows("第 2 次回归 · 已完成");
    console.log("Second timer slot triggered without UI submission or clock override");
  }
  await click("暂停计划");
  await shows("恢复计划");
  await send("Page.reload");
  await shows("恢复计划");
  await click("恢复计划");
  await shows("调整周期");
  await click("调整周期");
  await fill("[aria-label=回归周期]", "1440");
  await click("保存周期");
  await shows("每 1 天");
  await shows("32 个配对题次");
  console.log("Scheduled baseline, 32 exact pairs, pause, page reload, resume and new interval passed");
}
async function checkAutomatic(personal=false){
  await go("create/auto");
  await shows("下载无答卷模板");
  await until("!!document.querySelector('.br-form select option:nth-child(2)')");
  await fill(".br-form select", "1");
  await fill(".br-form input[aria-label=任务名称]", "两路自动评测");
  await js(`(async () => {
    const response=await fetch('/api/evaluations/excel/automatic');
    const el=document.querySelector('[aria-label=换稿表格]');
    const dt=new DataTransfer();
    dt.items.add(new File([await response.blob()],'tasks.xlsx'));
    el.files=dt.files;
    el.dispatchEvent(new Event('change',{bubbles:true}));
  })()`);
  await shows("已读取 1 题");
  await shows("tasks.xlsx");
  await js(`(() => {
    const el = document.querySelector('input[aria-label=原稿]');
    const dt = new DataTransfer();
    dt.items.add(new File(["核对数量，给出数量、状态。"], "original.md"));
    el.files = dt.files;
    el.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  await shows("original.md");
  assert.equal(await js("document.querySelector('[aria-label=原稿正文]').value"), "核对数量，给出数量、状态。");
  await fill("[aria-label=第二稿正文]","核对实收数量，给出数量、状态。");
  if(personal){
    await click("添加我的 API");
    await fill(".api-add [name=base]","https://mine.invalid/v1");
    await fill(".api-add [name=secret]","browser-test-personal");
    await fill(".api-add [name=models]","own-a, own-b, remove-me");
    await js("document.querySelector('.api-add [name=save]').click()");
    await click("保存并选中");
    await shows("已添加并勾选 3");
    await shows("mine.invalid · own-a");
    assert.ok(await js("![document.body.innerText,JSON.stringify(localStorage),JSON.stringify(sessionStorage)].join('').includes('browser-test-personal')"));
    const item=(name)=>"[...document.querySelectorAll('.api-item')].find(e=>e.innerText.includes('"+name+"'))";
    await js(item("own-a")+".querySelector('.api-tools button').click()");
    await click("确认检查");
    await shows("已出现在服务返回的模型列表");
    await js(item("remove-me")+".querySelector('.api-tools button:last-child').click()");
    await click("确认删除");
    await shows("已删除 mine.invalid");
    await shows("已选 2 个 API");
    await click("预览模型与费用");
    await shows("总计 4 次");
    await shows("整批费用未知");
    assert.ok(await js("!document.querySelector('.auto-picker input[type=password]')"));
    await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
    await click("确认并开始付费评测");
    await shows("本批模型对比");
    await until("document.querySelectorAll('.auto-results a[href^=\"#report/\"]').length===2");
    await click("查看评测报告");
    await shows("未提供单价");
    await go("create/auto");
    await shows("mine.invalid · own-b");
    assert.ok(await js("!document.querySelector('.auto-models input:checked')"));
    console.log("Personal key, multiple models, probe, deletion, private submission, unpriced report and reload passed");
    return;
  }
  await js("document.querySelector('.auto-models input[value=one]').click()");
  await js("document.querySelector('.auto-models input[value=two]').click()");
  await click("预览模型与费用");
  await shows("总计 4 次");
  await js("document.querySelector('.auto-models input[value=two]').click()");
  await shows("预览模型与费用");
  await js("document.querySelector('.auto-models input[value=two]').click()");
  await click("预览模型与费用");
  await shows("总计 4 次");
  assert.ok(await js("document.querySelector('.auto-picker .primary').disabled"));
  await fill(".auto-picker input[type=password]","test-confirm");
  await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
  await until("!document.querySelector('.auto-picker .primary').disabled");
  await click("确认并开始付费评测");
  await shows("本批模型对比");
  await until("document.querySelectorAll('.auto-results a[href^=\"#report/\"]').length===2");
  await click("查看评测报告");
  await shows("固定加载两份正文");
  await shows("本批模型对比");
  const rows = await js("[...document.querySelectorAll('.auto-results tbody tr')].map(tr=>[...tr.cells].slice(2,4).map(t=>t.innerText))");
  assert.deepEqual(rows,[["0 / 1","1 / 1"],["1 / 1","0 / 1"]]);
  await js("document.querySelector('.ev-approval summary').click()");
  await fill(".ev-approval input","browser-only");
  await click("核对版本与审批记录");
  await js("document.querySelector('.trial-review summary').click()");
  await fill(".trial-review input[type=password]", "browser-only");
  await click("读取复核材料");
  await shows("已复核 0 / 2 条");
  await fill(".trial-review .grid input", "信息充分");
  await fill(".trial-review .grid select", "no");
  await fill(".trial-review textarea", "缺少数量");
  await fill(".trial-review input[type=password]", "browser-only");
  await click("提交独立意见");
  await shows("已复核 1 / 2 条");
  assert.equal(await js("document.querySelector('.trial-review input[type=password]').value"), "");
  await js("document.querySelector('.trial-review summary').click()");
  await shows("逐题复核");
  await js("document.querySelectorAll('.auto-results a[href^=\"#report/\"]')[1].click()");
  await shows("固定加载两份正文");
  await until("document.querySelector('.auto-results tbody tr:nth-child(2)')?.innerText.includes('当前')");
  console.log("Two stub APIs, independent usage, cross-report links, protected fields and frozen preview passed");
}

// Exercise the normal worker, both engines and the delivery report in a temporary site.
// Only the final provider transport is replaced. The two jobs use separate fresh holdouts.
async function checkIteration(target) {
  const prompt = target === "prompt";
  const start = calls().length;
  await go("create/" + target);
  await until("!!document.querySelector('.job-basics select option[value=\"1\"]')");
  await fill(".job-basics select", "1");
  await fill("[aria-label=任务名称]", "离线到货核对 " + target);
  await js("document.querySelectorAll('.text-options input').forEach(el=>el.click())");
  await fill("[aria-label=原稿正文]", "分批复检，核对数量和状态。");
  await fill("[aria-label=第二稿正文]", "根据到货信息核对数量和状态。");
  await fill("[aria-label=评分方式]", "strict_json");
  await fill("[aria-label=案例输入1]", "应收六箱，分两批送达，首批一箱、第二批三箱。");
  await fill("[aria-label=参考答案1]", JSON.stringify({数量:4, 状态:"短少"}));
  await fill(".auto-picker .ev-line input[type=number]", "2");
  if (prompt) {
    await js("document.querySelector('.auto-models input[value=one]').click()");
  } else {
    await click("添加我的 API");
    await fill(".api-add [name=base]", "https://mine.invalid/v1");
    await fill(".api-add [name=secret]", "browser-source-only");
    await fill(".api-add [name=models]", "own-iteration");
    await click("本次使用并选中");
    await shows("已添加并勾选 1");
  }
  await click("预览模型与费用");
  await shows("总计 6 次");
  if (prompt) await fill(".auto-picker input[type=password]", "test-confirm");
  await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
  await click("确认并开始付费评测");
  await shows("查看评测报告", 30000);
  await click("查看评测报告");
  await shows("继续自动迭代");
  const source = await js("location.hash.split('/')[1].split('?')[0]");
  const frozen = () => js("fetch('/api/runs/" + source + "/evaluation/export').then(r=>r.json())");
  const personalIds = (run = "") => js(`fetch('/api/evaluations/automatic/providers${run ? "?source_run_id=" + run : ""}')
    .then(r=>r.json()).then(list=>list.filter(m=>m.scope).map(m=>m.id))`);
  const original = await frozen();
  assert.equal(original.trials.length, 6);
  assert.deepEqual(calls().slice(start), Array(6).fill(prompt ? "one" : "source"));
  const runs = () => js("fetch('/api/runs').then(r=>r.json()).then(rows=>rows.map(r=>r.id))");
  const before = await runs();
  await js("document.querySelector('.iteration summary').click()");
  await shows("高级设置 · 轮数与请求上限");
  await js("document.querySelector('.iteration [name=max_target_calls]').closest('details').querySelector('summary').click()");
  await shows(prompt ? "GEPA 最大轮数" : "Skill 正文 / SkillOpt");
  assert.deepEqual(await js("[...document.querySelectorAll('.iteration [name=variant] option')].map(o=>o.value)"), ["","V1","V2"]);
  assert.equal(await js("!!document.querySelector('.iteration [name=rounds]')"), prompt);
  assert.equal(await js("!!document.querySelector('.iteration [name=max_optimizer_tokens]')"), !prompt);
  if (!prompt) await fill(".iteration [name=max_optimizer_tokens]", "2048");
  await fill(".iteration [name=variant]", "V1");
  await until("document.querySelector('.iteration .iteration-diagnosis')?.innerText.includes('原稿诊断 · V1')");
  const diagnosis = () => js("document.querySelector('.iteration .iteration-diagnosis').innerText");
  assert.match(await diagnosis(), /答错 1 题次/);
  assert.match(await diagnosis(), /复答波动 1 题/);
  await fill(".iteration [name=variant]", "V2");
  await until("document.querySelector('.iteration .iteration-diagnosis')?.innerText.includes('原稿诊断 · V2')");
  assert.match(await diagnosis(), /答错 2 题次/);
  assert.match(await diagnosis(), /持续答错 1 题/);
  assert.match(await diagnosis(), /独立题 1 \/ 1/);
  assert.match(await diagnosis(), /题族 未知/);
  assert.doesNotMatch(await diagnosis(), /原稿诊断 · V1/);
  assert.equal(await js("document.querySelector('#iteration-validation').value + document.querySelector('#iteration-locked_test').value"), "");
  assert.equal(calls().length, start + 6);
  if (!prompt) {
    const authorization = "document.querySelector('.iteration [name=authorization_id]')";
    await until(authorization + " && !" + authorization + ".value");
    await click("新建临时授权");
    await fill(".iteration .api-add [name=secret]", "browser-iteration-only");
    await click("仅授权本次迭代");
    await until(authorization + "?.value.startsWith('me.')");
    assert.deepEqual(await personalIds(source), [await js(authorization + ".value")]);
    assert.deepEqual(await personalIds(), [], "A temporary iteration grant must not become an evaluation credential");
    assert.ok(await js("!document.querySelector('.iteration .api-add [name=secret]')"));
  }
  await fill(".iteration [name=goal]", "识别实际到货数量，核对状态");
  await js("document.querySelector('.iteration [name=critical_fields]').closest('details').querySelector('summary').click()");
  await fill(".iteration [name=critical_fields]", "数量， 状态");
  await js(`(async () => {
    const file = await fetch("/api/evaluations/excel/automatic").then(r=>r.blob());
    const el=document.querySelector('[aria-label=导入验证题]');
    const dt=new DataTransfer();
    dt.items.add(new File([file], "validation.xlsx"));
    el.files=dt.files;
    el.dispatchEvent(new Event("change", {bubbles:true}));
  })()`);
  await until("document.querySelector('#iteration-validation').value.includes('item-01')");
  const cases = holdouts[target].map(([family, text], i) => JSON.stringify({
    id: target+i, family, prompt: "核对到货，返回数量和状态",
    input: {内容:text}, expected:simulated[text], should_trigger:true,
  })).join("\n");
  await fill("#iteration-locked_test", cases.replace(holdouts[target][0][0], "manual"));
  if (prompt) await fill(".iteration [name=rounds]", "1");
  await fill(".iteration [name=max_target_calls]", "110");
  await fill(".iteration [name=max_optimizer_calls]", "40");
  await click("预览自动迭代");
  await shows("题族不能跨");
  await fill("#iteration-locked_test", cases);
  await fill(".iteration [name=max_target_calls]", "1");
  await click("预览自动迭代");
  await shows("尚未占用题目");
  await fill(".iteration [name=max_target_calls]", "110");
  if (prompt) {
    // Hold only the real preview response while the user closes the panel.
    // Reopening must not revive an approval for a stale configuration.
    await js(`(() => {
      const original = window.fetch;
      window.fetch = async (...args) => {
        const response = await original(...args);
        if (String(args[0]).endsWith("/iteration/preview")) {
          window.fetch = original;
          await new Promise(resolve => { window.releasePreview = resolve; });
        }
        return response;
      };
    })()`);
    await click("预览自动迭代");
    await until("typeof window.releasePreview === 'function'");
    await js("document.querySelector('.iteration summary').click()");
    await until("!document.querySelector('.iteration .iteration-diagnosis')");
    await js("window.releasePreview(); delete window.releasePreview");
    await until("!document.querySelector('.iteration fieldset').disabled");
    await js("document.querySelector('.iteration summary').click()");
    await shows("原稿诊断 · V2");
    assert.ok(await js("!document.querySelector('.iteration .auto-picker')"), "Preview received after closing must expire");
  }
  await click("预览自动迭代");
  await shows("作答上限 110 次");
  await shows((prompt ? "one" : "mine") + ".invalid/v1/chat/completions");
  await shows("未设金额上限");
  const budget = await js("document.querySelector('.iteration .iteration-budget').innerText");
  for (const label of ["原评测实耗", "输入 20 Token", "输出 4 Token", "训练作答最低预留 " + (prompt ? 4 : 11) + " 次",
    "训练作答上限 102 次", "独立验收预留 8 次", "分析与改稿上限 40 次"])
    assert.ok(budget.includes(label), label + " " + budget);
  assert.match(budget, prompt ? /¥0\.000028/ : /费用未知/);
  if (!prompt) assert.match(budget, /2048 Token（改稿）/);
  await send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: false});
  assert.ok(await js("document.querySelector('.iteration').getBoundingClientRect().right <= innerWidth"));
  await send("Emulation.clearDeviceMetricsOverride");
  const approved = ".iteration .auto-picker input[type=checkbox]", token = ".iteration .auto-picker input[type=password]";
  const confirm = "document.querySelector('.iteration .auto-picker .primary')";
  await js("document.querySelector('" + approved + "').click()");
  assert.equal(await js(confirm + ".disabled"), prompt);
  if (prompt) await fill(token, "test-confirm");
  else assert.ok(await js("!document.querySelector('" + token + "')"));
  assert.ok(await js("!" + confirm + ".disabled"));
  await fill(".iteration [name=max_target_calls]", "120");
  await shows("预览自动迭代");
  assert.ok(await js("!document.querySelector('.iteration .auto-picker')"));
  await click("预览自动迭代");
  await shows("作答上限 120 次");
  assert.ok(await js("!document.querySelector('" + approved + "').checked && !document.querySelector('" + token + "')?.value"));
  if (prompt) {
    await fill(token, "wrong-token");
    await js("document.querySelector('" + approved + "').click()");
    await click("确认并启动自动迭代");
    await shows("请核对团队执行口令");
    await click("预览自动迭代");
    await shows("作答上限 120 次");
  } else {
    const selected = ".iteration [name=authorization_id]";
    const id = await js("document.querySelector('" + selected + "').value");
    await fill(selected, "");
    assert.ok(await js("!document.querySelector('.iteration .auto-picker')"));
    await fill(selected, id);
    await click("预览自动迭代");
    await shows("作答上限 120 次");
  }
  if (prompt) await fill(token, "test-confirm");
  assert.ok(await js(confirm + ".disabled"));
  await js("document.querySelector('" + approved + "').click()");
  assert.deepEqual(await runs(), before);
  assert.equal(calls().length, start + 6);
  await click("确认并启动自动迭代");
  await shows("返回来源评测 #" + source);
  assert.ok(await js("location.hash.startsWith('#monitor/')"));
  const after = await runs();
  assert.deepEqual(after.slice(1), before);
  await shows("查看优化报告", 90000);
  await click("查看优化报告");
  await shows("返回来源评测 #" + source);
  await until("location.hash.startsWith('#report/" + after[0] + "') && !!document.querySelector('.report-verdict, .delivery')");
  const report = await js("fetch('/api/runs/" + after[0] + "/report').then(r=>r.json())");
  const raw = report.summary;
  const summary = typeof raw === "string" ? JSON.parse(raw) : raw;
  assert.equal(summary.optimizer_engine, prompt ? "gepa" : "skillopt");
  if (!prompt) {
    const edits = report.candidate_comparison.search.attempts.flatMap(attempt => attempt.calls);
    assert.ok(edits.length);
    for (const edit of edits)
      assert.deepEqual(edit.output_limits, { requested: 16384, authorized: 2048, effective: 2048 });
    await until("document.querySelector('.skillopt-review')?.parentElement.textContent.includes('官方请求 16384 · 授权 2048 · 实际发送 2048')");
  }
  assert.equal(summary.locked_test_passed, true);
  const usage = report.resource_consumption;
  const actual = usage.target_calls + usage.optimizer_calls;
  assert.ok(usage.target_calls > 8 && usage.optimizer_calls > 0);
  assert.deepEqual(calls().slice(start + 6), Array(actual).fill(prompt ? "one" : "renewed"));
  assert.equal(usage.total_tokens, actual * 12);
  assert.equal(usage.input_tokens, actual * 10);
  assert.equal(usage.output_tokens, actual * 2);
  assert.equal(usage.estimated_micro_cny, prompt ? actual * 14 : null);
  await shows(prompt ? "按确认单价估算费用" : "费用未知");
  await until(`!!document.querySelector('table[aria-label="逐稿收益与交付风险"] tbody tr[data-status="measured"]')`);
  const measured = await js(`[...document.querySelector('table[aria-label="逐稿收益与交付风险"] tr[data-status="measured"]').cells].slice(2).map(c=>c.innerText)`);
  assert.deepEqual(measured, ["4", "0", "0", "0", "0", "0 项"]);
  for (const text of ["新增修复", "恢复原有正确", "丢失修复", "新增误伤", "整题不变", "受保护项损失", "官方选稿", "独立验收", "复答稳定性未测", "本站用量"])
    await shows(text);
  await click("返回来源评测");
  await shows("继续自动迭代");
  assert.ok(await js("!document.querySelector('.iteration').open"));
  assert.deepEqual(await frozen(), original);
  if (!prompt) assert.deepEqual(await personalIds(source), []);
  assert.equal(calls().length, start + 6 + actual);
  assert.doesNotMatch(JSON.stringify([report, original, await js("[document.body.innerText,localStorage,sessionStorage]")]),
    /test-confirm|browser-source-only|browser-iteration-only/);
  console.log(target + " evaluation → V1/V2 diagnostic → preview, isolation, reapproval → " + summary.optimizer_engine +
    " → independent acceptance → unchanged source report passed", { source: 6, target: usage.target_calls, edits: usage.optimizer_calls });
}

async function fit(width) {
  await send("Emulation.setDeviceMetricsOverride", { width, height: 844, deviceScaleFactor: 1, mobile: false });
  await until("document.documentElement.scrollWidth <= innerWidth");
}

async function checkAgentExecution(url) {
  const table = '.agent-report table[aria-label="逐次执行"]';
  const countRows = count => until(`document.querySelectorAll('${table} tbody tr[data-case]').length === ${count}`);
  const report = async (count, terms) => {
    await shows("Agent 执行与交付");
    await countRows(count);
    const text = await js("document.querySelector('.agent-report').innerText");
    for (const term of ["预设脚本", "外部调用 0 次", ...terms]) assert.ok(text.includes(term), term);
    assert.ok(await js("!document.querySelector('.iteration')"));
  };
  const detail = async (id, arm, field, pair = false) => {
    const row = `${table} tr[data-case="${id}"][data-variant="${arm}"][data-repeat="1"]`;
    await js(`document.querySelector('${row} button').click()`);
    const modal = 'dialog[aria-label="题次证据"][open]';
    await until(`!!document.querySelector('${modal} .ev-event')`);
    const text = await js(`document.querySelector('${modal}').innerText`);
    for (const term of [id, field, "实际交付文件", "最终回复", "工具顺序"])
      assert.ok(text.includes(term), term);
    if (pair) {
      const peer = modal + " select[aria-label=同题对照]";
      await until(`document.querySelector('${peer}')?.options.length === 2`);
      await fill(peer, await js(`document.querySelector('${peer}').options[1].value`));
      await until(`document.querySelectorAll('${modal} article').length === 2`);
      const both = await js(`[...document.querySelectorAll('${modal} article')].map(a=>a.innerText)`);
      assert.ok(both.every(t => t.includes(id + " · 第 1 遍") && t.includes(field)));
    }
    await js(`[...document.querySelectorAll('${modal} button')].find(b=>b.innerText.includes("关闭")).click()`);
    await until(`!document.querySelector('${modal}')`);
  };
  const exportLink = '.agent-report a[href$="/export"]';
  await send("Page.navigate", { url: url + "/#dashboard" });
  await shows("还没有评测任务");
  const run = "p3-agent-execution-01";
  const catalog = await js("fetch('/api/evaluations/archives').then(r=>r.json())");
  assert.ok(catalog.some(item => item.run_id === run), "Missing Agent execution archive " + run);
  await click("查看使用示例");
  await shows("门店排期 · Agent 执行");
  await click("门店排期 · Agent 执行");
  await report(44, [
    "11 道独立题", "4 个题族", "官方通过 28/44", "误改 16/40", "完全恢复 12/16",
    "同操作恢复 4/8", "无文件 4", "由对改错 4", "回复冲突 4", "一致但文件错误 12",
    "漏加载 2 次", "误加载 2 次", "工具动作 184 次", "写入 60 次",
  ]);
  await fit(390);
  await fill("[aria-label=筛选执行情况]", "发生误改");
  await countRows(16);
  await detail("s02", "D", "已恢复 北岚西店", true);
  await fill("[aria-label=筛选执行情况]", "无文件");
  await countRows(4);
  await detail("s11", "C", "无文件");
  const history = await openArchive(exportLink);
  const frozen = JSON.parse(readFileSync(join(root, "docs/checkpoints/2026-12-31/agent-execution-01/report.json"), "utf8"));
  assert.deepEqual(history.report.assessments.agent_execution.outcomes, frozen.outcomes);
  assert.equal(history.trials.filter(t => t.delivery.status === "missing_file").length, 4);
  await report(44, ["误改 16/40"]);
  console.log("Agent archive verified against the frozen 44 runs, including corrections and absent files");

  await click("工作台");
  await shows("还没有评测任务");
  await click("Agent 评测");
  await shows("执行与恢复");
  await click("执行与恢复");
  await shows("载入图书调拨示例");
  await click("载入图书调拨示例");
  await shows("已读入 · probes.jsonl");
  await click("已读入 · probes.jsonl");
  const probes = 'textarea[aria-label="probes.jsonl"]';
  const input = await js(`document.querySelector('${probes}').value`);
  assert.ok(input.includes('"b01"'));
  await fill(probes, input.replace('"b01"', '"not-in-dataset"'));
  await click("预览评测计划");
  await until("!!document.querySelector('.form-error[role=alert]')");
  assert.ok(await js("!document.querySelector('#ev-confirm')"));
  assert.equal(await js("fetch('/api/projects').then(r=>r.json()).then(rows=>rows.length)"), 0);
  await fill(probes, input);
  await click("预览评测计划");
  await shows("确认执行");
  await shows("外部请求 0");
  assert.ok(await js("!document.querySelector('#ev-confirm input[type=password], [aria-label=执行证据]')"));
  await fit(390);
  await fit(1280);
  await click("确认执行");
  await until("location.hash.startsWith('#monitor/') && !!document.querySelector('.ev-progress')");
  const id = await js("location.hash.split('/')[1]");
  assert.match(id, /^\d+$/);
  await send("Page.reload");
  await until("/查看评测报告|本次未发布成绩/.test(document.body.innerText)", 300000);
  assert.ok(await js("document.body.innerText.includes('已发布 8 / 8')"), await js("document.body.innerText.slice(-350)"));
  await click("查看评测报告");
  await report(8, [
    "4 道独立题", "4 个题族", "官方通过 4/8", "误改 4/6", "完全恢复 2/4",
    "同操作恢复 2/4", "无文件 2", "回复冲突 2", "漏加载 1 次", "误加载 1 次",
  ]);
  await detail("b01", "D", "逐次写入");
  await detail("b02", "C", "石桥馆");
  await fit(390);
  await detail("b03", "D", "竹林馆");
  await detail("b04", "D", "无文件");
  const current = await openArchive(exportLink);
  assert.equal(current.report.run_id, id);
  assert.equal(current.report.source, "simulation");
  assert.equal(current.report.offline.external_calls, 0);
  const { rows } = current.report.assessments.agent_execution;
  assert.equal(current.trials.length, 8);
  assert.equal(rows.length, 8);
  for (const t of current.trials) {
    const row = rows.find(r => r.trial_id === t.trial_id);
    assert.equal(row.key.case, t.key.case);
    assert.equal(row.workspace.reset_verified, true);
    assert.equal(t.events.length, row.execution.actions);
    const missing = t.key.case === "b04";
    assert.equal(!t.file_sha256, missing);
    assert.equal(!t.answer, missing);
    assert.ok(t.final_reply);
    if (!missing) assert.equal(t.file_sha256, createHash("sha256").update(t.answer).digest("hex"));
  }
  const byCase = key => rows.find(r => r.key.case === key && r.key.candidate === "D");
  assert.deepEqual(byCase("b01").protected.restored, ["竹林馆"]);
  assert.deepEqual(byCase("b02").protected.remaining, ["石桥馆"]);
  assert.equal(byCase("b02").routing.outcome, "missed");
  assert.equal(byCase("b03").routing.outcome, "false_trigger");
  assert.equal(byCase("b03").delivery.status, "conflict");
  assert.equal(byCase("b04").delivery.status, "missing_file");
  await report(8, ["误改 4/6"]);
  await click("工作台");
  const link = `a.record-name[href="#report/${id}"]`;
  await until(`!!document.querySelector('${link}')`);
  await js(`document.querySelector('${link}').click()`);
  await report(8, ["完全恢复 2/4"]);
  await send("Network.clearBrowserCookies");
  await send("Page.navigate", { url: url + "/#dashboard" });
  await shows("还没有评测任务");
  for (const suffix of ["", "/export", "/trials/" + current.trials[0].trial_id]) {
    const path = `/api/runs/${id}/evaluation${suffix}`;
    assert.equal(await js(`fetch(${JSON.stringify(path)}).then(r=>r.status)`), 404);
  }
  console.log("Agent execution: 4 library cases × C/D, bad plan rejected, monitor, tools, delivery, archive, mobile and isolation passed");
}

async function checkWorkbooks(url) {
  await send("Page.navigate", { url: url + "/#dashboard" });
  await shows("还没有评测任务");
  assert.equal(await js("document.querySelector('.app').dataset.theme"), "dark");
  assert.ok(await js("!!document.querySelector('a[href=\"#create/workbook\"]')"), "Missing workbook entry on the dashboard");
  await click("工作簿执行");
  const box = id => `input[name=ids][value="${id}"]`;
  const toggle = id => js(`document.querySelector('${box(id)}').click()`);
  await until(`!!document.querySelector('${box("31011")}')`);
  await fit(390);
  await fill("[aria-label=新项目名称]", "离线工作簿复核");
  await fill("[aria-label=任务名称]", "金额汇总与税目分类");
  await toggle("31011");
  await click("预览工作簿任务");
  await shows("确认执行");
  await shows("2 份交付");
  await shows("费用 ¥0");
  await toggle("379-36");
  await shows("预览工作簿任务");
  assert.ok(await js("!document.body.innerText.includes('确认执行')"), "Changed workbooks require a fresh preview");
  await click("预览工作簿任务");
  await shows("确认执行");
  await shows("4 份交付");
  assert.equal(await js("fetch('/api/projects').then(r=>r.json()).then(rows=>rows.length)"), 1);
  await fit(1280);
  await click("确认执行");
  await until("!!document.querySelector('.ev-progress')");
  await until("/查看评测报告|本次未发布成绩/.test(document.body.innerText)", 180000);
  assert.ok(await js("document.body.innerText.includes('查看评测报告')"), await js("document.body.innerText.slice(-350)"));
  await click("查看评测报告");
  await shows("工作簿执行与交付检查");
  await shows("官方评分 · 指定区域的值");
  await shows("独立交付检查");
  const row = (id, variant) => `[data-workbook="${id}"][data-variant="${variant}"]`;
  const amount = row("31011", "V2");
  const format = row("379-36", "V1");
  assert.equal(await js("document.querySelectorAll('[data-workbook][data-variant]').length"), 4);
  for (const [selector, terms] of [[amount, ["通过", "缺少公式"]], [format, ["格式未满足"]]]) {
    const cells = await js(`[...document.querySelector('${selector}').cells].map(cell=>cell.innerText.trim())`);
    for (const term of terms) assert.ok(cells.includes(term), cells);
  }
  assert.ok(await js("!document.querySelector('.iteration, .ev-approval')"));
  await js("document.querySelectorAll('article details').forEach(d => d.open = true)");
  await shows("Sheet1!H10");
  await shows("Sheet1!H11");
  await shows("Sheet1!D6 = 120");
  if (await js("document.body.innerText.includes('变动后不符')")) {
    await shows("1323.8168 → 1376.2169");
    await shows("1323.8168 → 1323.8168");
  } else await shows("未确认");
  await fit(390);
  const anchor = `document.querySelector('${amount} a[href*="/workbooks/"]')`;
  const download = await js(anchor + ".href");
  const downloads = mkdtempSync(join(dir, "downloads-"));
  await send("Browser.setDownloadBehavior", { behavior: "allow", downloadPath: downloads });
  await js(anchor + ".click()");
  const file = () => readdirSync(downloads).find(name => name.endsWith(".xlsx"));
  for (let i = 0; i < 100 && !file(); i++) await wait(100);
  assert.ok(file(), "XLSX download missing");
  const delivered = join(downloads, file());
  // Reopen the actual delivered file. Its value passes even though its formula is absent.
  execFileSync(python, ["-B", "-c", `
from openpyxl import load_workbook
from sys import argv
cell = load_workbook(argv[1], data_only=False).worksheets[0]["R6"]
assert cell.data_type == "n" and abs(cell.value - 1323.8168) < 1e-6, cell.value
`, delivered], { cwd: root, env });
  const archive = await openArchive('a[href$="/export"]');
  assert.equal(archive.report.source, "workbook");
  assert.equal(archive.report.offline.external_calls, 0);
  const { deliveries, calculator } = archive.report.assessments.workbook;
  assert.equal(deliveries.length, 4);
  const check = (id, variant) => deliveries.find(d => d.id === id && d.variant === variant);
  const sum = check("31011", "V2");
  assert.equal(sum.official_ok, true);
  assert.equal(sum.output_sha, createHash("sha256").update(readFileSync(delivered)).digest("hex"));
  assert.equal(sum.formula.reason, "formula_missing");
  if (calculator) {
    assert.equal(sum.formula.probe.reason, "probe_mismatch");
    assert.deepEqual(sum.formula.probe.probe_mismatch, ["Sheet1!R6"]);
  } else assert.equal(sum.formula.probe.status, "unverified");
  assert.equal(check("379-36", "V1").format.requirements.failed_cells, 2);
  assert.equal(check("379-36", "V2").format.requirements.status, "pass");
  await shows("工作簿执行与交付检查");
  await click("工作台");
  await shows("金额汇总与税目分类");
  await click("金额汇总与税目分类");
  await shows("工作簿执行与交付检查");
  await send("Network.clearBrowserCookies");
  await send("Page.navigate", { url: url + "/#dashboard" });
  await shows("还没有评测任务");
  assert.equal(await js(`fetch(${JSON.stringify(download)}).then(r=>r.status)`), 404);
  console.log("Workbooks: 2 public tasks × 2 scripts, recalculation, format, download, archive, mobile and access checks passed", { calculator });
}

async function checkFirstUse(url) {
  // Exercise the visible controls. Do not create a project, task or draft via an API.
  const press = async (text, selector = "a,button,summary") => {
    const point = await js(`(() => {
      const e = [...document.querySelectorAll(${JSON.stringify(selector)})].find(el =>
        el.getClientRects().length && !el.matches(':disabled') && el.innerText.includes(${JSON.stringify(text)}));
      if (!e) return;
      e.scrollIntoView({block:"center",behavior:"instant"});
      const r = e.getBoundingClientRect(), x = r.x + r.width/2, y = r.y + r.height/2;
      return e.contains(document.elementFromPoint(x,y)) && {x,y};
    })()`);
    assert.ok(point, "Not reachable by pointer: " + (text || selector));
    for (const type of ["mousePressed", "mouseReleased"])
      await send("Input.dispatchMouseEvent", {type, ...point, button:"left", clickCount:1});
  };
  await send("Page.navigate", { url });
  await shows("还没有评测任务");
  await fit(1280);
  await press("Prompt 评测");
  await shows("本地替身 one");
  await fit(390);
  const missing = await js("document.querySelector('.preview-missing').innerText");
  for (const item of ["任务名称", "Prompt 原稿", "案例 1", "选择模型"]) assert.ok(missing.includes(item), missing);
  await press("任务名称", ".preview-missing button");
  assert.equal(await js("document.activeElement.getAttribute('aria-label')"), "任务名称");
  await fill("[aria-label=任务名称]", "社区超市配送门槛");
  await fill("[aria-label=原稿正文]", deliveryPrompt);
  for (const [i, [group, question, reference]] of delivery.entries()) {
    if (i) await press("添加案例");
    await fill("[aria-label=业务分组" + (i+1) + "]", group);
    await fill("[aria-label=案例输入" + (i+1) + "]", question);
    await fill("[aria-label=参考答案" + (i+1) + "]", reference);
  }
  await press("", "[aria-label=预留验证和独立验收题]");
  for (const [group, part] of [["普通订单","train"], ["优惠券","validation"], ["拼单","locked_test"]])
    await fill("[aria-label=分区·" + group + "]", part);
  await press("", ".auto-models input[value=one]");
  const limit = "[name=max_micro_cny]";
  async function preview(button, expected, sent) {
    assert.ok(await js("document.querySelector('[name=max_micro_cny]')?.getClientRects().length"),
      "No visible yuan limit for " + button);
    await fill(limit, "0.000001");
    await press(button);
    await until("[...document.querySelectorAll('[role=alert]')].some(el=>/预算|上限|预留/.test(el.innerText))");
    assert.equal(calls().length, sent);
    assert.ok(await js("!document.querySelector('.auto-picker .primary')"));
    await fill(limit, "1");
    await press(button);
    await shows(expected);
    await shows((sent ? "本次迭代金额上限 " : "本批金额上限 ") + "¥1.000000");
    await fit(390);
    if (!sent) {
      assert.ok(await js(`(() => {
        const prices = document.querySelector(".fee-preview");
        return prices.parentElement.scrollWidth <= prices.parentElement.clientWidth + 1 &&
          ["单次最大输出", "预留预算"].every(label => {
            const cell = prices.querySelector('[data-title="' + label + '"]');
            return cell?.getBoundingClientRect().right <= innerWidth &&
              getComputedStyle(cell, "::before").content.includes(label);
          });
      })()`), "Prices and output limits must be visible without a horizontal swipe");
    }
    await fit(1280);
    assert.equal(calls().length, sent);
    assert.ok(await js("document.querySelector('.auto-picker .primary').disabled"));
    await fill(".auto-picker input[type=password]", "test-confirm");
    await press("", ".auto-picker > label input[type=checkbox]");
  }
  await preview("预览模型与费用", "总计 2 次", 0);
  await shows("预留 2 道验证题和 2 道独立验收题");
  assert.deepEqual(await js("fetch('/api/projects').then(r=>r.json()).then(a=>a.map(p=>p.name))"), ["社区超市配送门槛"]);
  await press("确认并开始付费评测");
  await shows("查看评测报告", 30000);
  await press("查看评测报告");
  await shows("继续自动迭代");
  assert.ok(await js("!!document.querySelector('.iteration summary')"), "The creator should have edit access without reloading");
  await shows("本批金额上限 ¥1.000000");
  await shows("¥0.000028");
  assert.deepEqual(calls().sort(), ["0","1"]);
  const source = await js("location.hash.split('/')[1].split('?')[0]");
  const sourceExport = () => js("fetch('/api/runs/" + source + "/evaluation/export').then(r=>r.json())");
  const original = await sourceExport();
  assert.equal(original.trials.length, 2);
  await press("继续自动迭代");
  await shows("原稿诊断 · V1");
  await shows("答错 1 题次");
  await shows("已预留验证题和独立验收题");
  await fill(".iteration [name=goal]", "实付恰好 50 元也应免运费，保留原来的正确结论。");
  // Leave the advanced settings untouched. A first-time user need not estimate call counts.
  await preview("预览自动迭代", "独立验收预留 4 次", 2);
  await shows("¥0.000028");
  await press("确认并启动自动迭代");
  await shows("查看优化报告", 90000);
  await press("查看优化报告");
  await shows("整题修复 1 题");
  await shows("整题误伤 0 题");
  const final = await js("fetch('/api/runs/' + location.hash.split('/')[1].split('?')[0] + '/report').then(r=>r.json())");
  const summary = JSON.parse(final.summary);
  assert.equal(summary.locked_test_baseline_score, 0.5);
  assert.equal(summary.locked_test_candidate_score, 1);
  assert.equal(summary.locked_test_passed, true);
  assert.doesNotMatch(await js("document.querySelector('.report-verdict').innerText"), /budget_exhausted/);
  const audit = calls().slice(2);
  assert.ok(audit.includes("edit") && audit.includes("2") && audit.includes("3"));
  assert.ok(audit.slice(0, -4).every(key => !["4","5"].includes(key)));
  assert.deepEqual(audit.slice(-4).sort(), ["4","4","5","5"]);
  assert.equal(final.resource_consumption.estimated_micro_cny, audit.length * 14);
  const spent = final.resource_consumption.amount;
  assert.equal(spent.max_micro_cny, 1000000);
  assert.equal(spent.sent, audit.length);
  assert.equal(spent.pending_micro_cny, 0);
  assert.equal(spent.spent_micro_cny, audit.length * 14);
  await shows("本次迭代金额上限 ¥1.000000");
  await shows("按确认单价估算费用 ¥" + (spent.spent_micro_cny / 1e6).toFixed(6));
  await fit(390);
  await press("迭代审批");
  await press("核对版本与审批记录");
  await shows("独立验收通过");
  const reason = "补上正好达标的拼单，低于门槛的仍收费。";
  await submitOpinion("adopt", reason);
  await send("Page.reload");
  await shows("迭代审批");
  await press("迭代审批");
  await press("核对版本与审批记录");
  await shows(reason);
  await fit(1280);
  await press("返回来源评测");
  await shows("继续自动迭代");
  assert.deepEqual(await sourceExport(), original);
  await press("工作台");
  await shows("最近任务");
  await shows("社区超市配送门槛");
  await press("查看使用示例");
  await shows("Agent 回读与纠错");
  await press("Agent 回读与纠错");
  await shows("216 / 216");
  assert.deepEqual(calls().slice(2), audit);
  console.log("First use: empty dashboard → manual delivery cases → both budget corrections → GEPA defaults → adoption → archive",
    { source: 2, iteration: audit.length, acceptance: 4, estimate: final.resource_consumption.estimated_micro_cny });
}

async function checkManualReservations() {
  await go("create/skill");
  await until("!!document.querySelector('.job-basics select option[value=\"1\"]')");
  await fill(".job-basics select", "1");
  await fill("[aria-label=任务名称]", "剧院改签手续费 · 仅预览");
  await fill("[aria-label=原稿正文]", theatrePrompt);
  await fill("[aria-label=评分方式]", "strict_json");
  for (const [i, [, family,, input, fee]] of theatre.entries()) {
    if (i) await click("添加案例");
    await fill("[aria-label=业务分组" + (i+1) + "]", family);
    await fill("[aria-label=案例输入" + (i+1) + "]", input);
    const field = "[aria-label=参考答案" + (i+1) + "]";
    const expected = {处理: fee ? "受理" : "拒签", 手续费: fee};
    if (i > 1) await fill(field, JSON.stringify(expected));
    else {
      await js("[...document.querySelectorAll('button')].filter(b=>b.innerText.includes('按字段填写'))[" + i + "].click()");
      const rule = n => "dialog[open].reference-editor .reference-field:nth-child(" + n + " of .reference-field)";
      await until("!!document.querySelector('dialog[open].reference-editor input')");
      if (!i) {
        await fill(rule(1) + " input", "处理");
        await click("添加字段");
        await fill(rule(2) + " input", "手续费");
        await fill(rule(2) + " select", "number");
        await fit(390);
        assert.ok(await js("document.querySelector('dialog[open]').scrollWidth <= document.querySelector('dialog[open]').clientWidth"));
      } else {
        // Only field names and types are reusable. Values must be entered for the new case.
        assert.deepEqual(await js("[...document.querySelectorAll('dialog[open] .reference-field .input')].map(i=>i.value)"),
          ["处理","string","","手续费","number",""]);
      }
      await fill(rule(1) + " label:nth-child(3) input", expected.处理);
      await fill(rule(2) + " label:nth-child(3) input", String(fee));
      await js("document.querySelector('dialog[open] button.primary').click()");
      assert.deepEqual(JSON.parse(await js("document.querySelector('" + field + "').value")), expected);
      await fit(1280);
    }
  }
  await js("document.querySelector('[aria-label=预留验证和独立验收题]').click()");
  await shows("请为每个业务分组选定分区");
  await fill("[aria-label=分区·单票]", "train");
  await fill("[aria-label=分区·家庭套票]", "validation");
  for (const family of ["联票", "包厢", "过期"]) await fill("[aria-label=分区·" + family + "]", "locked_test");
  await js("document.querySelector('.auto-models input[value=one]').click()");
  await click("预览模型与费用");
  await shows("总计 2 次");
  await shows("预留 2 道验证题和 4 道独立验收题");
  await fill(".auto-picker input[type=password]", "test-confirm");
  await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
  await fill("[name=max_micro_cny]", "0.5");
  assert.ok(await js("!document.querySelector('.auto-picker .primary')"));
  await click("预览模型与费用");
  await shows("本批金额上限 ¥0.500000");
  assert.ok(await js("!document.querySelector('.auto-picker input[type=password]').value && document.querySelector('.auto-picker .primary').disabled"));
  await fill("[aria-label=分区·包厢]", "validation");
  assert.ok(await js("!document.querySelector('.auto-picker .primary')"));
  await click("预览模型与费用");
  await shows("预留 3 道验证题和 3 道独立验收题");
  const folder = mkdtempSync(join(dir, "manual-"));
  await send("Browser.setDownloadBehavior", {behavior:"allow", downloadPath:folder});
  await click("下载数据集");
  const file = join(folder, "cases.json");
  for (let i=0; i<100 && !existsSync(file); i++) await wait(100);
  const saved = JSON.parse(readFileSync(file, "utf8"));
  assert.equal(saved.version, 2);
  assert.equal(saved.partitions["包厢"], "validation");
  await go("dashboard");
  await shows("还没有评测任务");
  await go("create/skill");
  await until("!!document.querySelector('[aria-label=导入案例]')");
  const { root: dom } = await send("DOM.getDocument");
  const { nodeId } = await send("DOM.querySelector", {nodeId:dom.nodeId, selector:"[aria-label=导入案例]"});
  await send("DOM.setFileInputFiles", {nodeId, files:[file]});
  await until("document.querySelector('[aria-label=分区·包厢]')?.value === 'validation'");
  assert.ok(await js("document.querySelector('[aria-label=预留验证和独立验收题]').checked"));
  await shows("独立验收 3 题");
  assert.deepEqual(calls(), []);
  await go("dashboard");
  await shows("还没有评测任务");
}

async function checkBusinessCycle() {
  await go("create/prompt");
  await until("!!document.querySelector('.job-basics select option[value=\"1\"]')");
  await fill(".job-basics select", "1");
  await fill("[aria-label=任务名称]", "剧院改签手续费复核");
  await js("document.querySelectorAll('.text-options input').forEach(el=>el.click())");
  await fill("[aria-label=原稿正文]", theatrePrompt);
  await fill("[aria-label=第二稿正文]", theatrePrompt + "按实付金额的百分之十收取。");
  await click("上传 Excel");
  await uploadSheet("theatre", [
    ["题号", "题族", "题目", "输入", "分区", "参考·手续费", "参考·处理"],
    ...theatre.map(([id, family, partition, input, fee]) =>
      [id, family, "核对本次改签。", input, partition, fee, fee ? "受理" : "拒签"]),
  ], "[aria-label=换稿表格]");
  await until("!!document.querySelector('[aria-label=预留验证和独立验收题]')?.checked");
  assert.deepEqual(await js("[...document.querySelectorAll('[aria-label^=\"分区·\"]')].map(el=>el.value).sort()"),
    ["locked_test", "locked_test", "locked_test", "train", "validation"]);
  assert.deepEqual(calls(), []);
  for (const [i, name, direction] of [[0, "改签多收", "high"], [1, "改签少收", "low"]]) {
    await click("添加风险");
    const rule = `.br-rule:nth-child(${i+1} of .br-rule)`;
    await fill(rule + " input", name);
    for (const [j, value] of ["手续费", direction, "critical", "处理", '"受理"'].entries()) {
      await fill(rule + " label:nth-child(" + (j+2) + ") select", value);
    }
  }
  await js("document.querySelector('.auto-models input[value=one]').click()");
  await click("预览模型与费用");
  await shows("总计 6 次");
  await shows("本次仅评测 2 道开发题，冻结 2 条风险规则");
  await shows("预留 2 道验证题和 4 道独立验收题");
  await fit(390);
  await fit(1280);
  assert.deepEqual(calls(), []);
  await fill(".auto-picker input[type=password]", "test-confirm");
  await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
  await click("确认并开始付费评测");
  await shows("查看评测报告", 30000);
  await click("查看评测报告");
  await shows("继续自动迭代");
  assert.deepEqual(calls().sort(), ["d1","d1","d1","d2","d2","d2"]);
  const source = await js("location.hash.split('/')[1].split('?')[0]");
  const frozen = () => js("fetch('/api/runs/" + source + "/evaluation/export').then(r=>r.json())");
  const original = await frozen();
  assert.equal(original.trials.length, 6);
  for (const [, , phase, input] of theatre)
    if (phase !== "开发") assert.ok(!JSON.stringify(original).includes(input));
  await shows("版本审批");
  await js("document.querySelector('.ev-approval summary').click()");
  await shows("无指令对照 V0 没有可替换的正文");
  await click("核对版本与审批记录");
  await shows("审批记录 · 0 条");
  for (const risk of ["改签多收消除", "改签少收新增"])
    assert.equal(await js(`document.querySelector('[aria-label=${risk}]').innerText`), "1");
  await submitOpinion("hold", "多收纠正，但新增少收。");
  await js("document.querySelector('.iteration summary').click()");
  await fill(".iteration [name=variant]", "V1");
  await shows("原稿诊断 · V1");
  await shows("题族 1 / 1");
  await until("document.querySelector('[data-testid=iteration-reserved]')?.innerText.includes('已预留')");
  await shows("沿用初评的风险规则");
  assert.ok(await js("!document.querySelector('#iteration-validation, #iteration-locked_test')"));
  await fill(".iteration [name=goal]", "按实付总价计算手续费，过期拒签并免收。");
  await js("document.querySelector('.iteration [name=critical_choice][value=处理]').click()");
  await js("document.querySelector('.iteration [name=max_target_calls]').closest('details').querySelector('summary').click()");
  await fill(".iteration [name=rounds]", "1");
  await fill(".iteration [name=max_target_calls]", "110");
  await fill(".iteration [name=max_optimizer_calls]", "40");
  await click("预览自动迭代");
  await shows("独立验收预留 8 次");
  await fill(".iteration .auto-picker input[type=password]", "test-confirm");
  await js("document.querySelector('.iteration .auto-picker input[type=checkbox]').click()");
  await fill(".iteration [name=max_micro_cny]", "0.5");
  assert.ok(await js("!document.querySelector('.iteration .auto-picker .primary')"));
  await click("预览自动迭代");
  await shows("本次迭代金额上限 ¥0.500000");
  assert.ok(await js("!document.querySelector('.iteration .auto-picker input[type=password]').value && document.querySelector('.iteration .auto-picker .primary').disabled"));
  await fill(".iteration .auto-picker input[type=password]", "test-confirm");
  await js("document.querySelector('.iteration .auto-picker input[type=checkbox]').click()");
  assert.equal(calls().length, 6);
  await click("确认并启动自动迭代");
  await shows("查看优化报告", 90000);
  await click("查看优化报告");
  await shows("返回来源评测 #" + source);
  await until("!!document.querySelector('[data-testid=iteration-business-risk]')");
  const risk = await js("document.querySelector('[data-testid=iteration-business-risk]').innerText");
  for (const label of ["改签多收", "改签少收", "整题修复 1 题", "整题误伤 3 题", "受保护项损失 3 题", "关键字段损失 1 题"])
    assert.ok(risk.includes(label), risk);
  const cells = await js("[...document.querySelectorAll('table[aria-label=冻结的业务风险] tbody tr')].map(row=>[...row.cells].slice(1).map(c=>c.innerText))");
  assert.deepEqual(cells, [["3","1","0","0","0"], ["3","1","1","0","0"]]);
  await js("document.querySelector('[data-testid=iteration-business-risk] details summary').click()");
  await until("[...document.querySelectorAll('table[aria-label=验收逐题风险] tbody tr')].filter(r=>r.innerText.includes('不适用')).length===1");
  const readReport = () => js("fetch('/api/runs/' + location.hash.split('/')[1].split('?')[0] + '/report').then(r=>r.json())");
  const report = await readReport();
  const summary = JSON.parse(report.summary);
  const evidence = report.candidate_comparison.business_risk;
  assert.equal(summary.optimizer_engine, "gepa");
  assert.equal(summary.validation_winner_score, 1);
  assert.equal(evidence.candidate_id, summary.validation_winner_id);
  assert.equal(summary.locked_test_baseline_score, 0.75);
  assert.equal(summary.locked_test_candidate_score, 0.25);
  assert.equal(summary.locked_test_passed, false);
  assert.equal(evidence.critical_losses, 1);
  assert.equal(evidence.protected_losses, 3);
  assert.deepEqual(evidence.critical_fields, ["处理"]);
  assert.deepEqual(evidence.rules.map(r => [r.name, r.field, r.kind, r.priority, r.where, r.equals]), [
    ["改签多收", "手续费", "high", "critical", "处理", '"受理"'],
    ["改签少收", "手续费", "low", "critical", "处理", '"受理"'],
  ]);
  // t4's wrong "受理" must not make the rejected request count as overcharging.
  assert.deepEqual(evidence.risks.map(r => [r.applicable, r.introduced]), [[3, 1], [3, 1]]);
  const audit = calls().slice(6);
  assert.ok(audit.includes("edit") && audit.includes("v1") && audit.includes("v2"));
  assert.ok(!audit.slice(0,-8).some(id=>id.startsWith("t")));
  assert.deepEqual(audit.slice(-8).sort(), ["t1","t1","t2","t2","t3","t3","t4","t4"]);
  await shows("迭代审批");
  await js("document.querySelector('.ev-approval summary').click()");
  await click("核对版本与审批记录");
  await shows("审批记录 · 0 条");
  await shows("独立验收未通过");
  await fit(390);
  await fit(1280);
  await submitOpinion("keep", "验收新增多收和少收，保留原稿。");
  await send("Page.reload");
  await shows("迭代审批");
  await js("document.querySelector('.ev-approval summary').click()");
  await click("核对版本与审批记录");
  await shows("验收新增多收和少收，保留原稿。");
  assert.deepEqual((await readReport()).candidate_comparison, report.candidate_comparison);
  await click("返回来源评测");
  await shows("版本审批");
  await js("document.querySelector('.ev-approval summary').click()");
  await click("核对版本与审批记录");
  await shows("多收纠正，但新增少收。");
  await shows("审批记录 · 1 条");
  assert.deepEqual(await frozen(), original);
  assert.deepEqual(calls().slice(6), audit);
  console.log("Theatre: reserved Excel, V0/V1/V2, two conditional fee risks, GEPA, frozen decisions passed",
    { source: original.trials.length, iteration: audit.length, acceptance: 8 });
}

async function submitOpinion(choice, reason) {
  await fill(".ev-approval select[name=decision]", choice);
  await fill(".ev-approval textarea", reason);
  await click("提交审批意见");
  await shows("已追加审批记录，原稿未变更。");
  await shows(reason);
}

async function checkBusinessReview() {
  const archive = join(root, "docs/checkpoints/2026-12-29/business-review/rental-review.zip");
  execFileSync(python, ["-B", "-m", "zipfile", "-e", archive, dir], { cwd: root, env });
  await go("create/pack");
  await shows("Excel 快速换稿");
  await click("Excel 快速换稿");
  await until("!!document.querySelector('.br-form select option:nth-child(2)')");
  await fill(".br-form select", "1");
  await fill(".br-form input[aria-label=任务名称]", "离线换稿");
  for (const [label, file] of [["换稿表格", "review.xlsx"], ["原稿", "SKILL.md"], ["第二稿", "SKILL.v2.md"]]) {
    const { root: dom } = await send("DOM.getDocument");
    const { nodeId } = await send("DOM.querySelector", {nodeId:dom.nodeId, selector:"[aria-label=" + label + "]"});
    await send("DOM.setFileInputFiles", {nodeId, files:[join(dir, file)]});
    await until("!document.querySelector('.br-form').disabled");
  }
  await shows("64 对");
  await click("添加风险");
  await fill(".br-rule input", "等款错误排队");
  await fill(".br-rule label:nth-child(2) select", "排队");
  await fill(".br-rule label:nth-child(3) select", "high");
  await fill(".br-rule label:nth-child(5) select", "处理");
  await fill(".br-rule label:nth-child(6) select", '"等款"');
  await click("预览换稿评测");
  await shows("确认离线评测");
  await fill(".br-rule label:nth-child(4) select", "critical");
  await shows("预览换稿评测");
  await click("预览换稿评测");
  await shows("128 份答卷");
  await click("确认离线评测");
  await shows("查看评测报告", 60000);
  await click("查看评测报告");
  await shows("版本审批");
  await js("document.querySelector('.ev-approval summary').click()");
  await fill(".ev-approval input", "browser-only");
  await click("核对版本与审批记录");
  await shows("逐题复核");
  await js("document.querySelector('[aria-label=等款错误排队新增]').click()");
  await shows("4 / 64 对");
  assert.deepEqual(await js("[...document.querySelectorAll('.br-options button')].map(b=>b.innerText.slice(0,3))"),
    ["q19","q19","q30","q30"]);
  await click("清除风险筛选");
  await fill("[aria-label=查找题号]", "q07");
  await shows("2 / 64 对");
  assert.equal(await js("document.querySelector('.br-detail').innerText.match(/新增错误/g)?.length"), 3);
  console.log("Excel review, rule freeze, protected evidence, risk pairs and both-wrong detail passed");
}

async function checkHistory() {
  await shows("还没有评测任务");
  assert.ok(await js('!document.querySelector(".high-score")'));
  await click("查看使用示例");
  await shows("¥5.93");
  await shows("55/72");
  await shows("23/32");
  await shows("2/4");
  await go("report/p2-reliability-02");
  await shows("216 / 216");
  await shows("827 次历史请求");
  await shows("52 / 72");
  for (const [tab, metric] of [
    ["Skill 路由", "误加载"],
    ["Agent 执行", "成功操作"],
    ["交付一致性", "冲突"],
    ["成本与时延", "P95 时延"],
  ]) {
    await click(tab);
    await shows(metric);
  }
  await click("对比分组");
  await shows("字段修复 19，受损 15");
  await shows("¥1.514400");
  await click("整题误伤");
  await until("document.querySelectorAll('tbody tr').length===3");
  await click("并排查看");
  await until("document.querySelectorAll('dialog article').length===2");
  await shows("实际交付文件");
  await shows("工具顺序");
  await click("关闭");
  await js("document.querySelector('[aria-label=互换组别]').click()");
  await shows("字段修复 15，受损 19");
  await click("整题误伤");
  await until("document.querySelectorAll('tbody tr').length===6");
  await go("create");
  for (const text of ["仅评测", "版本对比", "自动迭代"]) await shows(text);
  console.log("Archive totals, paired evidence, reverse comparison and legacy modes passed");
}
try {
  let url;
  const lines = createInterface({ input: api.stderr });
  for await (const line of lines) {
    url = line.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) break;
  }
  assert.ok(url, "API did not start");
  const target = await send("Target.createTarget", { url: "about:blank" });
  sessionId = (await send("Target.attachToTarget", { ...target, flatten: true })).sessionId;
  await send("Runtime.enable");
  await send("Page.enable");
  if (firstUse) {
    await checkFirstUse(url);
  } else if (agentExecution) {
    await checkAgentExecution(url);
  } else if (workbook) {
    await checkWorkbooks(url);
  } else if (localMode) {
    await send("Emulation.setDeviceMetricsOverride", {width: 390, height: 844, deviceScaleFactor: 1, mobile: false});
    await send("Page.navigate", { url: url+"/#dashboard" });
    await shows("还没有评测任务");
    const theme = () => js("document.querySelector('.app').dataset.theme");
    assert.equal(await theme(), "dark");
    await js("document.querySelector('.theme-button').click()");
    await until("document.querySelector('.app').dataset.theme === 'light'");
    await send("Page.reload");
    await shows("还没有评测任务");
    assert.equal(await theme(), "light");
    await js("document.querySelector('.theme-button').click()");
    await go("report/p2-reliability-02?tab=0");
    await shows("216 / 216");
    assert.equal(await theme(), "dark");
    await click("工作台");
    await shows("还没有评测任务");
    assert.equal(await js("document.querySelectorAll('.launcher').length"), 3);
    assert.ok(await js("document.body.scrollWidth <= innerWidth"));
    await click("评测任务");
    await shows("还没有评测任务");
    await click("离线复核");
    await shows("下载原始答卷模板");
    await click("工作台");
    await shows("最近任务");
    await click("Agent 评测");
    await shows("载入示例任务");
    await click("工作台");
    await shows("最近任务");
    await click("Skill 评测");
    await shows("添加我的 API");
    assert.ok(await js("!document.body.innerText.match(/登录|账号与权限|退出登录/)"));
    assert.ok(await js("document.body.scrollWidth <= innerWidth"));
    await send("Emulation.clearDeviceMetricsOverride");
    const first = await js("fetch('/api/auth/me').then(r=>r.json())");
    assert.ok(first.local && !first.admin && first.can_create);
    assert.equal(await js(`fetch('/api/projects',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"name":"本机项目"}'}).then(r=>r.json()).then(p=>p.id)`),1);
    await send("Page.reload");
    await shows("本机项目");
    assert.equal((await js("fetch('/api/auth/me').then(r=>r.json())")).id,first.id);
    if (businessCycle) {
      await checkManualReservations();
      await checkBusinessCycle();
    } else if (iteration) {
      await checkIteration("prompt");
      await checkIteration("skill");
    } else if (testModels && automatic) {
      await checkAutomatic(true);
      await go("create/prompt");
      await shows("怎样算通过");
      await until("!!document.querySelector('.job-basics select option[value=\"1\"]')");
      await fill(".job-basics select","1");
      await fill("[aria-label=任务名称]","消息分类");
      await fill("[aria-label=原稿正文]","只返回类别名");
      await click("填入示例");
      await js("document.querySelector('.auto-models input[value=one]').click()");
      await click("预览模型与费用");
      await shows("总计 1 次");
      await js("document.querySelector('.text-options label:nth-child(2) input').click()");
      await shows("预览模型与费用");
      await click("预览模型与费用");
      await shows("总计 2 次");
      await js("document.querySelector('.text-options label:nth-child(2) input').click()");
      await click("预览模型与费用");
      await shows("总计 1 次");
      await fill(".auto-picker input[type=password]", "test-confirm");
      await js("document.querySelector('.auto-picker > label input[type=checkbox]').click()");
      await click("确认并开始付费评测");
      await shows("查看评测报告", 30000);
      await click("查看评测报告");
      await shows("还有 1 次未通过");
      assert.ok(await js("!document.querySelector('.ev-approval, .ev-banner a[href*=candidates]')"));
      await click("工作台");
      await shows("消息分类");
      await click("数据集");
      await shows("怎样算通过");
      await fill("[aria-label=评分方式]", "rules");
      await click("填入示例");
      await shows("不得出现");
      await click("用于 Skill 评测");
      await shows("待测 Skill");
      await until("document.querySelector('[aria-label=案例输入1]')?.value.includes('周五')");
      assert.equal(await js("document.querySelector('[aria-label=评分方式]').value"), "rules");
      await click("模型管理");
      await shows("own-b");
      console.log("Single Prompt, changed control budget, report, task list, case rules and model management passed");
    }
    await send("Network.clearBrowserCookies");
    await send("Page.navigate", {url: url+"/#team"});
    await shows("最近任务");
    const second = await js("fetch('/api/auth/me').then(r=>r.json())");
    assert.notEqual(first.id,second.id);
    assert.deepEqual(await js("fetch('/api/projects').then(r=>r.json())"),[]);
    assert.ok(await js("fetch('/api/evaluations/automatic/providers').then(r=>r.json()).then(a=>a.every(x=>!x.scope))"));
    console.log("Direct local entry without login, reload, project and model separation passed");
  } else {
  await send("Page.navigate", { url });
  await until("!!document.querySelector('[aria-label=用户名]')");
  await fill("[aria-label=用户名]", "复核员");
  await fill("[aria-label=登录密码]", "local-review-only");
  await click("登录");
  await checkHistory();
  await checkScopes();
  await checkJob(false);
  const archive = await openArchive('a[href$="/export"]');
  assert.equal(archive.trials.length, 32);
  await shows("32 / 32");
  await checkVersions(false);
  if (process.argv.includes("--versions")) await checkVersions(true);

  if (process.argv.includes("--simulation")) await checkJob(true);
  await go("create/pack");
  await shows("从 Excel 粘贴题单");
  await js("document.querySelector('[aria-label=粘贴题单]').closest('details').open=true");
  const row = 'new-1\tcount\t计算件数\t{"甲":5}\t{"总数":5}\t是';
  await fill("[aria-label=粘贴题单]", row + "\n" + row);
  await click("生成题单");
  await shows("第 2 行题号重复");
  await uploadExcel("dataset", "题号\t题族\t题目\t输入 JSON\t参考答案 JSON\t应加载\n" + row);
  await click("生成题单");
  await until("document.querySelector('fieldset textarea.ev-editor').value.includes('new-1')");
  const item = JSON.parse(await js("document.querySelector('fieldset textarea.ev-editor').value"));
  assert.equal(item.should_trigger, true);
  assert.deepEqual(item.expected, { 总数: 5 });
  console.log("Excel workbook dataset and answers, duplicate and six-column import passed");
  await click("载入示例任务");
  await click("DeepSeek 在线实测");
  await shows("在线执行未就绪");
  await fill('[aria-label="Agent 执行框架"]', "pi");
  await fill("fieldset input[type=number]", "120");
  await fill('fieldset input[step="0.01"]', "1.5");
  await click("预览评测计划");
  await shows("外部请求 120 · ¥1.5");
  await shows("确认并开始付费评测");
  assert.ok(await js("document.querySelector('#ev-confirm .btn.primary').disabled"));
  assert.ok(await js("!document.querySelector('[aria-label=执行证据]')"));
  await shows("Pi 1.10.0 · 配置模型");
  await shows("Pi 系统指令和工具记录");
  await fill('[aria-label="Agent 执行框架"]', "opencode");
  await until("!document.querySelector('#ev-confirm')");
  await click("预览评测计划");
  await shows("OpenCode 系统指令和工具记录");
  assert.ok(await js("document.querySelector('#ev-confirm .btn.primary').disabled"));
  console.log("Pi and OpenCode paid previews only, switching resets approval, unconfigured dispatch disabled; auto worker", automatic);
  await checkRegression();
  if (automatic) await checkBusinessReview();
  let sharedReport;
  if (automatic && testModels) {
    await checkAutomatic();
    sharedReport = await js("location.hash.slice(1)");
    await checkAutomatic(true);
  }
  await go("team");
  await shows("创建账号");
  await fill("[aria-label=新用户名]", "reader");
  await fill("form:has([aria-label=新用户名]) input[type=password]", "reader-local-only");
  await click("创建账号");
  await shows("reader");
  await fill("[aria-label=管理项目]", "1");
  await fill("[aria-label=成员用户名]", "reader");
  await click("添加或变更角色");
  await shows("移除成员");
  await js("document.querySelector('.workspace-nav summary').click()");
  await shows("退出登录");
  await click("退出登录");
  await until("!!document.querySelector('[aria-label=用户名]')");
  await fill("[aria-label=用户名]", "reader");
  await fill("[aria-label=登录密码]", "reader-local-only");
  await click("登录");
  await shows("最近任务");
  if(testModels) assert.ok(await js("fetch('/api/evaluations/automatic/providers').then(r=>r.json()).then(a=>a.length===2 && a.every(x=>!x.scope))"));
  assert.ok(await js('!sessionStorage.getItem("loopforge.pack.draft.v1")'));
  assert.ok(await js('!document.querySelector(".launchers")'));
  assert.deepEqual(
    await js('(async()=>await (await fetch("/api/projects")).json().then(p=>p.map(x=>x.id)))()'),
    [1],
  );
  await go("report/1");
  await shows("32 / 32");
  assert.ok(await js("!document.querySelector('.iteration')"));
  if (sharedReport) {
    await go(sharedReport);
    await shows("继续自动迭代需要此项目的编辑权限");
    assert.ok(await js("!document.querySelector('.iteration')"));
    await js("document.querySelector('.iteration-readonly summary').click()");
    await fill(".iteration-readonly [name=variant]", "V1");
    await shows("原稿诊断 · V1");
    assert.ok(await js("!document.querySelector('#iteration-validation, .iteration-authorization')"));
  }
  await go("monitor/regressions?plan=1");
  await shows("32 个配对题次");
  assert.ok(await js('!document.body.innerText.includes("暂停计划")'));
  assert.ok(await js('!document.body.innerText.includes("结束计划")'));
  console.log("Viewer history and restricted schedule controls passed");
  await go("report/2");
  await shows("找不到运行 #2");
  assert.equal(await js('fetch("/api/runs/2/evaluation/export").then(r=>r.status)'), 404);
  await go("team");
  await shows("修改我的密码");
  assert.ok(await js('!document.body.innerText.includes("创建账号")'));
  console.log(
    "Account creation, viewer grant, logout, draft isolation, allowed report and denied foreign report/export passed",
  );
  }
  assert.deepEqual(errors, []);
} finally {
  clearTimeout(timeout);
  await stop();
}
