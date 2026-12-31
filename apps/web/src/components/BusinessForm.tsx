import { CaseEditor, initialCases, dataset, type Cases } from "./TestCases";
import { useState } from "react";
import { useTaskBasics } from "./TaskBasics";
import { Plan, request } from "../hooks/evaluation";
import { readSheet, type BusinessSheet as Sheet } from "./ExcelUpload";
import { rememberRun } from "./RunPicker";
import { Risk, kinds, priorities, display } from "./BusinessReview";

import { Batch, BatchConfirmation, ModelPicker, autoUrl } from "./Automatic";

function skill(text: string) {
  return text.startsWith("---")
    ? text
    : "---\nname: workbook-review\ndescription: 按业务规则处理输入并返回约定字段\n---\n\n" + text;
}

function joinAnswers(plan: Plan, sheet: Sheet) {
  const pairs = new Map(sheet.pairs.map((p) => [p.case + ":" + p.repeat, p]));
  if (plan.template.length !== pairs.size * 2) throw Error("题次总数不匹配，请重新预览。");
  return plan.template
    .map((row) => {
      const pair = pairs.get(row.case + ":" + row.repeat);
      if (!pair || (row.candidate !== "V1" && row.candidate !== "V2"))
        throw Error("版本配对异常，请重新预览。");
      // Python reads JSONL with splitlines(), including Unicode line separators.
      return JSON.stringify({ ...row, answer: pair[row.candidate] }).replace(
        /[\u0085\u2028\u2029]/g,
        (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"),
      );
    })
    .join("\n");
}

function RuleEditor({
  fields,
  rules,
  update,
}: {
  fields: Sheet["fields"];
  rules: Risk[];
  update: (rules: Risk[]) => void;
}) {
  const keys = Object.keys(fields);
  const options = keys.map((k) => (
    <option key={k} value={k}>
      {k}
    </option>
  ));
  return (
    <>
      <div className="ev-line">
        <h3>风险规则（可选）</h3>
        <button
          className="btn"
          disabled={rules.length >= 30}
          onClick={() =>
            update([
              ...rules,
              {
                name: "",
                field: keys[0],
                kind: "error",
                priority: "watch",
                where: "",
                equals: "",
              },
            ])
          }
        >
          添加风险
        </button>
      </div>
      {rules.length > 0 && <p>按参考值筛选要检查的题目，风险只作提示，不改分。</p>}
      {rules.map((r, i) => {
        const patch = (part: Partial<Risk>) => update(rules.map((v, j) => (j === i ? { ...v, ...part } : v)));
        return (
          <div className="br-rule" key={i}>
            <label>
              风险名称
              <input
                className="input"
                maxLength={80}
                placeholder="例如 超发"
                value={r.name}
                onChange={(e) => patch({ name: e.target.value })}
              />
            </label>
            <label>
              核对字段
              <select className="input" value={r.field} onChange={(e) => patch({ field: e.target.value })}>
                {options}
              </select>
            </label>
            <label>
              触发方式
              <select
                className="input"
                value={r.kind}
                onChange={(e) => patch({ kind: e.target.value as Risk["kind"] })}
              >
                {Object.entries(kinds).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label>
              关注级别
              <select
                className="input"
                value={r.priority}
                onChange={(e) => patch({ priority: e.target.value as Risk["priority"] })}
              >
                {Object.entries(priorities).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label>
              限定参考字段
              <select
                className="input"
                value={r.where}
                onChange={(e) => {
                  const where = e.target.value;
                  patch({ where, equals: where ? fields[where][0] : "" });
                }}
              >
                <option value="">全部适用题</option>
                {options}
              </select>
            </label>
            {r.where && (
              <label>
                参考值等于
                <select
                  className="input"
                  value={r.equals}
                  onChange={(e) => patch({ equals: e.target.value })}
                >
                  {fields[r.where].map((v) => (
                    <option key={v} value={v}>
                      {display(v)}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <button className="btn" onClick={() => update(rules.filter((_, j) => j !== i))}>
              移除
            </button>
          </div>
        );
      })}
    </>
  );
}

export default function BusinessForm({
  back,
  automatic = false,
  initial,
  single = false,
  target = "skill",
}: {
  back?: () => void;
  automatic?: boolean;
  initial?: Cases;
  single?: boolean;
  target?: "skill" | "prompt";
}) {
  const task = useTaskBasics();
  const [sheet, load] = useState<Sheet>();
  const [sheetName, setSheetName] = useState("");
  const [filenames, setFilenames] = useState(["", ""]);
  const [skills, setSkills] = useState(["", ""]);
  const [rules, update] = useState<Risk[]>([]);
  const [paired, pair] = useState(!single);
  const [baseline, control] = useState(false);
  const [manual, enter] = useState(single);
  const [cases, change] = useState(() => initial ?? initialCases());
  const count = manual ? cases.rows.length : (sheet?.cases ?? 0);
  const arms = 1 + Number(paired) + Number(baseline);
  const risksEnabled = !manual && paired && !baseline;
  const kind = target === "prompt" ? "Prompt" : "Skill";
  const [plan, freeze] = useState<Plan>();
  const [batch, previewBatch] = useState<Batch>();
  const [apis, setApis] = useState<string[]>([]);
  const [repeats, repeat] = useState("1");
  function invalidate() {
    freeze(undefined);
    previewBatch(undefined);
  }
  const [error, fail] = useState("");
  const [busy, wait] = useState(false);

  async function run(action: () => Promise<void>) {
    wait(true);
    fail("");
    try {
      await action();
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
    }
  }

  async function upload(file: File) {
    load(undefined);
    update([]);
    const value = await readSheet(file, automatic ? "automatic" : "review");
    setSheetName(file.name);
    load(value);
  }

  async function preview() {
    if (!skills[0].trim() || (paired && !skills[1].trim()))
      throw Error("请填写" + (paired ? "两份" : "待测") + kind + " 正文。");
    if (automatic && paired && skills[0] === skills[1]) throw Error("两份内容相同。请修改第二版或取消对比。");
    if (!manual && !sheet) throw Error("请先上传 Excel 表格。");
    const material = manual ? dataset(cases) : sheet!.dataset;
    const fields = task.details();
    if (risksEnabled && rules.some((r) => !r.name.trim())) throw Error("请填写风险名称或移除空规则。");
    const common = {
      ...fields,
      risks: (risksEnabled ? rules : []).map((r) => ({ ...r, name: r.name.trim() })),
    };
    if (automatic) {
      if (!apis.length) throw Error("请至少选择一个 API。");
      if (
        !Number.isSafeInteger(Number(repeats)) ||
        Number(repeats) < 1 ||
        Number(repeats) > 2048 ||
        count * arms * Number(repeats) > 4096
      )
        throw Error("每题每版答 1 至 2048 次，每个模型合计最多 4096 次。");
      const result = await request<Batch>(autoUrl + "preview", {
        ...common,
        apis,
        repeats: Number(repeats),
        dataset: material,
        target,
        baseline,
        grader: manual ? cases.grader : "strict_json",
        abs_tol: manual && cases.grader === "numeric" ? Number(cases.tolerance) : 0,
        original: skills[0],
        candidate: paired ? skills[1] : undefined,
      });
      task.assign(result.project_id);
      previewBatch(result);
      return;
    }
    if (!sheet) return;
    const result = await request<Plan>("/api/evaluations/preview", {
      ...common,
      mode: "imported",
      files: {
        "SKILL.md": skill(skills[0]),
        "SKILL.v2.md": skill(skills[1]),
        "dataset.jsonl": sheet.dataset,
        "config.yaml":
          "version: 1\nbusiness: workbook\nmodel: imported\nrepeats: " +
          sheet.repeats +
          "\ngrader: strict_json\n",
      },
    });
    task.assign(result.preview.project_id);
    freeze(result);
  }

  async function start(token: string) {
    if (!batch) return;
    const r = await request<{ run_ids: number[] }>(autoUrl + "runs", {
      plan_ids: batch.plan_ids,
      seals: batch.seals,
      approve_budget: batch.budget,
      access_token: token,
    });
    rememberRun(r.run_ids[0]);
    window.location.hash = "monitor/" + r.run_ids[0];
  }
  async function confirm() {
    if (!plan || !sheet) return;
    const result = await request<{ run_id: number }>("/api/evaluations/runs", {
      plan_id: plan.plan_id,
      seal: plan.seal,
      evidence_jsonl: joinAnswers(plan, sheet),
    });
    rememberRun(result.run_id);
    window.location.hash = "monitor/" + result.run_id;
  }

  return (
    <div className="ev">
      {!back && (
        <p className="entry-intro">
          {!automatic ? (
            "已有两版结果时，在本地核对同一批案例。只评分，不调用模型。"
          ) : target === "skill" ? (
            <>
              模型每次都会收到 Skill 正文。如需检查是否主动加载或调用工具，请选{" "}
              <a href="#create/pack">Agent 评测</a>。
            </>
          ) : (
            "提示词将作为系统指令。准备一条或多条用户输入，按你选的条件检查回答。"
          )}
        </p>
      )}
      <fieldset
        disabled={busy}
        className="card task-form br-form"
        onChange={() => {
          invalidate();
          fail("");
        }}
      >
        {back && (
          <div className="ev-line">
            <h2>复核已有答卷</h2>
            <button className="btn" onClick={back}>
              返回任务包
            </button>
          </div>
        )}
        {task.inputs}
        <div className="ev-line form-step">
          <h3>
            <span>1</span>
            {automatic ? "待测 " + kind : "两版 Skill"}
          </h3>
          {automatic && (
            <div className="text-options">
              <label>
                <input type="checkbox" checked={paired} onChange={(e) => pair(e.target.checked)} />
                对比第二版
              </label>
              <label>
                <input type="checkbox" checked={baseline} onChange={(e) => control(e.target.checked)} />
                加测不带{target === "skill" ? " Skill" : "提示词"}的结果
              </label>
            </div>
          )}
        </div>
        {baseline && (
          <p>
            同一批案例额外作答一次作为对照，保留相同的输出格式要求。
            {paired && "三组报告可任选两组比较，版本审批和风险规则仅支持双稿任务。"}
          </p>
        )}
        <div className={paired ? "grid two skill-texts" : "skill-texts"}>
          {["原稿", "第二稿"].slice(0, paired ? 2 : 1).map((label, i) => {
            const put = (s: string, filename = "") => {
              setSkills((v) => v.map((old, j) => (i === j ? s : old)));
              setFilenames((v) => v.map((old, j) => (i === j ? filename : old)));
            };
            return (
              <div key={label}>
                <div className="skill-caption">
                  <b>{paired ? label : kind + " 正文"}</b>
                  <label className="skill-upload">
                    {filenames[i] || "上传文件"}
                    <input
                      type="file"
                      aria-label={label}
                      accept=".md,.txt"
                      onChange={(e) => {
                        const f = e.target.files?.[0];
                        e.target.value = "";
                        if (f)
                          void run(async () => {
                            put("");
                            if (f.size > 2097152) throw Error("文件超过 2 MiB");
                            put(
                              new TextDecoder("utf-8", { fatal: true }).decode(await f.arrayBuffer()),
                              f.name,
                            );
                          });
                      }}
                    />
                  </label>
                </div>
                <textarea
                  placeholder={
                    target === "prompt"
                      ? "例如：将留言分成咨询或投诉，只返回类别名称。"
                      : "粘贴技能说明，或上传 SKILL.md / .txt 文件"
                  }
                  className="textarea"
                  aria-label={label + "正文"}
                  value={skills[i]}
                  onChange={(e) => put(e.target.value)}
                />
              </div>
            );
          })}
        </div>
        <div className="ev-line form-step">
          <h3>
            <span>2</span>
            {automatic ? "测试案例与通过条件" : "上传题单和答卷"}
          </h3>
          {automatic && (
            <div className="ev-switch">
              <button
                type="button"
                aria-pressed={manual}
                onClick={() => {
                  enter(true);
                  invalidate();
                  fail("");
                }}
              >
                手填或导入案例
              </button>
              <button
                type="button"
                aria-pressed={!manual}
                onClick={() => {
                  enter(false);
                  invalidate();
                  fail("");
                }}
              >
                上传 Excel
              </button>
            </div>
          )}
        </div>
        {manual ? (
          <CaseEditor
            cases={cases}
            change={(v) => {
              invalidate();
              fail("");
              change(v);
            }}
          />
        ) : (
          <>
            <div className="ev-line">
              <small>
                {automatic
                  ? "逐字段核对名称、类型和值。请在指令里写清返回哪些字段。"
                  : "同一行填写参考值与两版作答。"}
              </small>
              <div className="ev-actions">
                {automatic ? (
                  <a href="/api/evaluations/excel/automatic" download>
                    下载无答卷模板
                  </a>
                ) : (
                  <>
                    <a href="/api/evaluations/excel/review" download>
                      下载分字段模板
                    </a>
                    <a href="/api/evaluations/excel/replies" download>
                      下载原始答卷模板
                    </a>
                  </>
                )}
              </div>
            </div>
            <label className="sheet-upload">
              <strong>{sheet ? "更换 Excel" : "选择 Excel"}</strong>
              <span>
                {sheet
                  ? sheetName + " · 重新上传会清空风险规则"
                  : automatic
                    ? "每题一行，含输入和参考值，无需答卷"
                    : "每题每遍一行，含参考值和两版答卷"}
              </span>
              <input
                aria-label="换稿表格"
                type="file"
                accept=".xlsx"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  e.target.value = "";
                  if (f) void run(() => upload(f));
                }}
              />
            </label>
            {sheet && (
              <strong role="status">
                已读取 {sheet.cases} 题{" "}
                {!automatic && (
                  <>
                    × {sheet.repeats} 遍 · {sheet.pairs.length} 对
                  </>
                )}{" "}
                · {Object.keys(sheet.fields).join("、")}
              </strong>
            )}
          </>
        )}
        {automatic && (
          <ModelPicker
            apis={apis}
            setApis={(ids) => {
              invalidate();
              setApis(ids);
            }}
            repeats={repeats}
            repeat={repeat}
            cases={count}
            arms={arms}
          />
        )}
        {sheet && risksEnabled && (
          <RuleEditor
            fields={sheet.fields}
            rules={rules}
            update={(v) => {
              invalidate();
              update(v);
            }}
          />
        )}
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        {busy && <p role="status">处理中…</p>}
        {batch ? (
          <BatchConfirmation batch={batch} start={(token) => run(() => start(token))} />
        ) : !plan ? (
          <div className="preview-action">
            <small>刷新或离开页面将清空表单</small>
            <button className="btn primary" onClick={() => run(preview)}>
              {automatic ? "预览模型与费用" : "预览换稿评测"}
            </button>
          </div>
        ) : (
          <div className="ev-line">
            <strong>
              {plan.preview.name} · {plan.preview.cases} 题 × {plan.preview.repeats} 遍 × 2 版 ·{" "}
              {plan.preview.planned} 份答卷 · {rules.length} 条风险规则 · 费用 ¥0
            </strong>
            <button className="btn primary" onClick={() => run(confirm)}>
              确认离线评测
            </button>
          </div>
        )}
      </fieldset>
    </div>
  );
}
