import { CaseEditor, CaseError, initialCases, dataset, type Cases } from "./TestCases";
import { CasePartitions, partitionCases, type Counts } from "./CasePartitions";
import { useMemo, useRef, useState } from "react";
import { useTaskBasics } from "./TaskBasics";
import { Plan, request } from "../hooks/evaluation";
import { readSheet, type BusinessSheet as Sheet } from "./ExcelUpload";
import { rememberRun } from "./RunPicker";
import { Risk, kinds, priorities, display } from "./BusinessReview";

import { Batch, BatchConfirmation, ModelPicker, autoUrl } from "./Automatic";
import { budgetInput } from "./AmountLimit";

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
          disabled={!keys.length || rules.length >= 30}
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
      {rules.length > 0 && <p>按参考值筛选适用案例。风险单独报告，不改分。</p>}
      {rules.map((r, i) => {
        const patch = (part: Partial<Risk>) => update(rules.map((v, j) => (j === i ? { ...v, ...part } : v)));
        const choices = keys.includes(r.where) ? fields[r.where] : [];
        return (
          <div className="br-rule" key={i} data-rule={i}>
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
                {!keys.includes(r.field) && <option value={r.field} disabled>请重新选择字段</option>}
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
                {r.where && !choices.length && <option value={r.where} disabled>请重新选择字段</option>}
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
                  {!choices.includes(r.equals) && <option value={r.equals} disabled>请重新选择参考值</option>}
                  {choices.map((v) => (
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
  const task = useTaskBasics({ sameName: true });
  const form = useRef<HTMLFieldSetElement>(null);
  const [sheet, load] = useState<Sheet>();
  const [sheetName, setSheetName] = useState("");
  const [filenames, setFilenames] = useState(["", ""]);
  const [skills, setSkills] = useState(["", ""]);
  const sheetRules = useState<Risk[]>([]);
  const manualRules = useState<Risk[]>([]);
  const [paired, pair] = useState(!single);
  const [baseline, control] = useState(false);
  const [manual, enter] = useState(single);
  const [rules, update] = manual ? manualRules : sheetRules;
  const [cases, change] = useState(() => initial ?? initialCases());
  const assignments = manual ? cases.partitions : sheet?.partitions;
  const grader = manual ? cases.grader : "strict_json";
  const material = useMemo(() => {
    if (!automatic || (!manual && !sheet)) return {};
    try {
      const source = manual ? dataset(cases) : sheet!.dataset;
      return { split: partitionCases(source, assignments, grader === "strict_json") };
    } catch (e) {
      const row = e instanceof CaseError ? e.number : null;
      return { error: (e as Error).message, row };
    }
  }, [automatic, manual, cases, sheet, assignments, grader]);
  const { split } = material;
  const count = split?.counts.train.cases ?? (manual && !assignments ? cases.rows.length : 0);
  const arms = 1 + Number(paired) + Number(baseline);
  const riskFields =
    !manual && !assignments ? sheet?.fields : grader === "strict_json" ? split?.fields : undefined;
  const kind = target === "prompt" ? "Prompt" : "Skill";
  const [plan, freeze] = useState<Plan>();
  const [batch, previewBatch] = useState<Batch>();
  const [apis, setApis] = useState<string[]>([]);
  const [repeats, repeat] = useState("1");
  const [amount, setAmount] = useState("");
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
    const value = await readSheet(file, automatic ? "automatic" : "review", automatic).catch((e) => {
      if (!sheet) throw e;
      throw Error((e as Error).message + "。未替换，仍保留 " + sheetName + " 和已有风险规则。");
    });
    update([]);
    setSheetName(file.name);
    load(value);
  }

  // Keep the guidance and the actual preview guard in sync.
  const missing: [string, string][] = [];
  if (task.needsName) missing.push(["任务名称", "[aria-label=任务名称]"]);
  if (task.needsProject) missing.push(["所属项目", "[aria-label=所属项目]"]);
  if (!skills[0].trim()) missing.push([kind + " 原稿", "[aria-label=原稿正文]"]);
  if (paired && !skills[1].trim()) missing.push(["第二稿", "[aria-label=第二稿正文]"]);
  else if (automatic && paired && skills[0] === skills[1])
    missing.push(["两份内容相同，请修改第二版或取消对比。", "[aria-label=第二稿正文]"]);
  if (!manual && !sheet) missing.push(["Excel 表格", "[aria-label=换稿表格]"]);
  if (material.error) {
    const i = material.row;
    const field = i && cases.rows[i-1].question.trim() ? "参考答案" : "案例输入";
    missing.push([material.error, !i ? ".case-editor input[type=number]" :
      grader === "rules" && field === "参考答案" ? `[data-case="${i}"] .rule-fields textarea` : `[aria-label="${field}${i}"]`]);
  }
  if (split?.issue) missing.push([split.issue, "[aria-label^='分区·']"]);
  if (riskFields) {
    const keys = Object.keys(riskFields);
    rules.forEach((r, i) => {
      if (!r.name.trim()) missing.push(["风险名称 " + (i + 1), `[data-rule="${i}"] input`]);
      else if (!keys.includes(r.field) || (r.where && (!keys.includes(r.where) || !riskFields[r.where].includes(r.equals))))
        missing.push(["请重新核对风险「" + r.name + "」的字段和参考值。", `[data-rule="${i}"] select`]);
    });
  }
  if (automatic && !apis.length) missing.push(["选择模型", ".auto-picker button"]);
  function jump(selector: string) {
    const input = form.current?.querySelector<HTMLElement>(selector);
    input?.scrollIntoView({ block: "center" });
    input?.focus({ preventScroll: true });
  }

  async function preview() {
    const common = {
      ...task.details(),
      risks: (riskFields ? rules : []).map((r) => ({ ...r, name: r.name.trim() })),
    };
    if (automatic) {
      if (!split) throw Error("请先准备测试案例。");
      if (
        !Number.isSafeInteger(Number(repeats)) ||
        Number(repeats) < 1 ||
        Number(repeats) > 2048 ||
        count * arms * Number(repeats) > 4096
      )
        throw Error("每题每版答 1 至 2048 次，每个模型合计最多 4096 次。");
      const limit = budgetInput(amount);
      const result = await request<Batch & { reserved?: Counts }>(autoUrl + "preview", {
        ...common,
        ...limit,
        apis,
        repeats: Number(repeats),
        ...split.payload,
        target,
        baseline,
        grader,
        abs_tol: manual && cases.grader === "numeric" ? Number(cases.tolerance) : 0,
        original: skills[0],
        candidate: paired ? skills[1] : undefined,
      });
      if ((result.budget.max_micro_cny ?? undefined) !== limit.max_micro_cny)
        throw Error("预览金额上限与填写值不一致，请重新预览。");
      if (
        result.cases !== count ||
        (assignments &&
          (result.reserved?.validation.cases !== split.counts.validation.cases ||
            result.reserved?.locked_test.cases !== split.counts.locked_test.cases))
      )
        throw Error("分区预览不一致，请核对题单后重新预览。");
      await task.assign(result.project_id);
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
    await task.assign(result.preview.project_id);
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
          {automatic && (
            <>只评测时，准备一条有通过条件的案例即可。还想自动改稿？可按业务分组预留选稿和验收用的新题，三部分合计 6 至 96 题，也可在报告中补题。<br /></>
          )}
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
        ref={form}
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
            {paired && "三组报告可任选两组比较，审批时请明确选择业务版本。"}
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
                            const keep = skills[i] ? "，仍保留原有正文" : "";
                            if (f.size > 2097152) throw Error("文件超过 2 MiB" + keep);
                            try {
                              const value = new TextDecoder("utf-8", { fatal: true }).decode(await f.arrayBuffer());
                              if (!value.trim()) throw Error();
                              put(value, f.name);
                            } catch {
                              throw Error("请上传有正文的 UTF-8 文本文件" + keep);
                            }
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
                  ? "按参考列逐字段核对。题族填写业务分组。预留时，每行分区填写开发、验证或独立验收。"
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
                · {Object.keys(riskFields ?? {}).join("、")}
              </strong>
            )}
          </>
        )}
        {split && (
          <CasePartitions
            split={split}
            assignments={assignments}
            set={(partitions) => {
              invalidate();
              if (manual) change({ ...cases, partitions });
              else if (sheet) load({ ...sheet, partitions });
            }}
          />
        )}
        {riskFields && (
          <RuleEditor
            fields={riskFields}
            rules={rules}
            update={(v) => {
              invalidate();
              update(v);
            }}
          />
        )}
        {automatic && (
          <ModelPicker
            apis={apis}
            amount={amount}
            setAmount={(value) => {
              invalidate();
              setAmount(value);
            }}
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
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        {busy && <p role="status">处理中…</p>}
        {batch ? (
          <>
            <p className="report-headline">
              本次仅评测 {batch.cases} 道开发题，冻结 {riskFields ? rules.length : 0} 条风险规则。
              {assignments && split &&
                `预留 ${split.counts.validation.cases} 道验证题和 ${split.counts.locked_test.cases} 道独立验收题，不计入本次调用。`}
            </p>
            <BatchConfirmation batch={batch} start={(token) => run(() => start(token))} />
          </>
        ) : !plan ? (
          <div className="preview-action">
            {missing.length > 0 && (
              <div className="ev-actions preview-missing" aria-label="待补充项">
                <small>待补充 · 点击定位</small>
                {missing.map(([message, selector]) => (
                  <button key={selector} type="button" className="ev-link" onClick={() => jump(selector)}>{message}</button>
                ))}
              </div>
            )}
            <small>刷新或离开页面将清空表单</small>
            <button className="btn primary" onClick={() => missing.length ? jump(missing[0][1]) : run(preview)}>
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
