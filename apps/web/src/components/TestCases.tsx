import { useEffect, useRef, useState } from "react";
import { readPartitions, type PartitionMap } from "./CasePartitions";

export const grading = {
  exact: "答案完全一致",
  numeric: "数值在允许误差内",
  rules: "满足内容规则",
  strict_json: "逐字段核对",
  json: "JSON 结构与值一致",
};
export type Grader = keyof typeof grading;
const hints: Record<Grader, string> = {
  exact: "适合分类和短答案。逐字比较，空格、换行也计入。",
  numeric: "适合计算结果。答案只填数值，按绝对误差判定。",
  rules: "适合通知、摘要等。只检查指定词语和字数，事实与写作质量仍需人工判断。",
  strict_json: "适合信息提取。可按字段填写参考值，核对名称、类型和值，另可标记业务风险。模型需返回单层 JSON 对象。",
  json: "适合含列表或嵌套字段的输出。忽略对象的键顺序，保留列表顺序。",
};
type Row = { family: string; question: string; answer: string; required: string; forbidden: string; limit: string };
export type Cases = { grader: Grader; tolerance: string; rows: Row[]; partitions?: PartitionMap };
const blank: Row = { family: "", question: "", answer: "", required: "", forbidden: "", limit: "" };
export function initialCases(): Cases {
  return { grader: "exact", tolerance: "0", rows: [{ ...blank }] };
}
const prompts: Record<Grader, [string, string]> = {
  exact: ["请把这条留言归为咨询或投诉。我的快递什么时候到？", "咨询"],
  numeric: ["单价 8 元，买 3 件应付多少元？", "24"],
  rules: ["写一份通知，提醒同事周五开会，说明时间待定。", ""],
  strict_json: ["提取下文的城市和天数。杭州停留三天。", '{"城市":"杭州","天数":3}'],
  json: ["按出现顺序列出城市。途经北京、上海。", '["北京","上海"]'],
};
function example(g: Grader): Row {
  const [question, answer] = prompts[g];
  return {
    ...blank,
    question,
    answer,
    ...(g === "rules" ? { required: "周五\n待定", forbidden: "已确定", limit: "60" } : {}),
  };
}
export class CaseError extends Error {
  constructor(readonly number: number, message: string) {
    super("案例 " + number + " · " + message);
  }
}
function expected(row: Row, g: Grader, i: number) {
  const error = (message: string) => new CaseError(i + 1, message);
  if (!row.question.trim()) throw error("请填写模型要处理的问题或材料。");
  if (g === "rules") {
    const lines = (v: string) =>
      v
        .split("\n")
        .map((x) => x.trim())
        .filter(Boolean);
    const contains = lines(row.required),
      excludes = lines(row.forbidden);
    if (!contains.length && !excludes.length && !row.limit) throw error("至少填写一条检查规则。");
    if (contains.some((k) => excludes.includes(k))) throw error("同一个词不能同时设为必含和禁用。");
    if (row.limit && (!Number.isInteger(+row.limit) || +row.limit < 1 || +row.limit > 1000000))
      throw error("字数上限须为 1 至 1000000 的整数。");
    return {
      ...(contains.length ? { contains } : {}),
      ...(excludes.length ? { excludes } : {}),
      ...(row.limit ? { max_length: +row.limit } : {}),
    };
  }
  if (!row.answer.trim()) throw error("请填写参考答案。");
  if (g === "numeric" && !Number.isFinite(Number(row.answer))) throw error("请填写纯数值。");
  if (g === "json" || g === "strict_json") {
    try {
      const obj = JSON.parse(row.answer);
      if (
        g === "strict_json" &&
        (!obj ||
          typeof obj !== "object" ||
          Array.isArray(obj) ||
          !Object.keys(obj).length ||
          Object.values(obj).some((v) => v !== null && typeof v === "object"))
      )
        throw Error();
      return obj;
    } catch {
      throw error(g === "strict_json" ? "请填写非空的单层 JSON 对象。" : "请填写合法 JSON。");
    }
  }
  return row.answer;
}
export function dataset(cases: Cases) {
  if (
    cases.grader === "numeric" &&
    (!cases.tolerance.trim() || !Number.isFinite(+cases.tolerance) || +cases.tolerance < 0)
  )
    throw Error("允许误差必须是非负数。");
  return cases.rows
    .map((row, i) =>
      JSON.stringify({
        id: "q" + (i + 1),
        family: row.family?.trim() || "manual",
        prompt: row.question,
        input: {},
        expected: expected(row, cases.grader, i),
        should_trigger: true,
      }).replace(/[\u0085\u2028\u2029]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")),
    )
    .join("\n");
}
export async function casesFromFile(file: Blob): Promise<Cases> {
  if (file.size > 2097152) throw Error("文件超过 2 MiB");
  const raw = JSON.parse(await file.text());
  if (
    (raw?.version !== 1 && raw?.version !== 2) ||
    typeof raw.grader !== "string" ||
    !Object.prototype.hasOwnProperty.call(grading, raw.grader) ||
    typeof raw.tolerance !== "string" ||
    !Array.isArray(raw.rows) ||
    !raw.rows.length ||
    raw.rows.length > 4096
  )
    throw Error();
  const v: Cases = {
    grader: raw.grader,
    tolerance: raw.tolerance,
    ...(raw.version === 2 || "partitions" in raw ? { partitions: readPartitions(raw.partitions) } : {}),
    rows: raw.rows.map((r: Row) => {
      const row = { ...blank };
      for (const k of Object.keys(row) as (keyof Row)[]) {
        if (k === "family" && r[k] === undefined && raw.version === 1) continue;
        if (typeof r[k] !== "string") throw Error();
        row[k] = r[k];
      }
      return row;
    }),
  };
  dataset(v);
  return v;
}

export function fileFromCases(cases: Cases) {
  dataset(cases);
  const rows = cases.rows.map((r) =>
    cases.grader === "rules"
      ? { ...r, answer: "" }
      : { ...blank, family: r.family, question: r.question, answer: r.answer },
  );
  // Older clients must reject a partitioned file instead of sending every row for initial scoring.
  const file = new Blob([JSON.stringify({ ...cases, version: cases.partitions ? 2 : 1, rows }, null, 2)], {
    type: "application/json",
  });
  if (file.size > 2097152) throw Error("数据集超过 2 MiB，请拆分后下载。");
  return file;
}

const types = { string: "文字", number: "数字", boolean: "是 / 否", null: "空值" };
type ReferenceField = { key: string; type: keyof typeof types; value: string };
const emptyField: ReferenceField = { key: "", type: "string", value: "" };

export function referenceAnswer(fields: ReferenceField[]) {
  const values = new Map<string, string | number | boolean | null>();
  for (const { key, type, value } of fields) {
    if (!key.trim()) throw Error("请填写字段名称。");
    if (values.has(key)) throw Error("字段名重复，请检查「" + key + "」。");
    if (type === "number") {
      const n = Number(value);
      const decimal = /^[-+]?(\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.exec(value.trim());
      if (!decimal || !Number.isFinite(n) || (n === 0 && /[1-9]/.test(decimal[1]))
        || (Number.isInteger(n) && !Number.isSafeInteger(n)))
        throw Error("请为「" + key + "」填写有效数字。长编号请用文字。");
      values.set(key, n);
    } else if (type === "boolean") {
      if (value !== "true" && value !== "false") throw Error("请为「" + key + "」选择是或否。");
      values.set(key, value === "true");
    } else values.set(key, type === "null" ? null : value);
  }
  return JSON.stringify(Object.fromEntries(values));
}

// Only write to the original answer when the user applies a valid edit.
function ReferenceEditor({ index, row, previous, save, close }: {
  index: number; row: Row; previous?: Row; save: (answer: string) => void; close: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [error, fail] = useState("");
  const [fields, edit] = useState<ReferenceField[]>(() => {
    const reuse = !row.answer.trim() && previous;
    try {
      const source = reuse || row;
      const values = expected({ ...source, question: "-" }, "strict_json", index);
      return Object.entries(values).map(([key, v]) => ({
        key, type: v == null ? "null" : typeof v as ReferenceField["type"],
        value: reuse || v == null ? "" : String(v),
      }));
    } catch {
      return [emptyField];
    }
  });
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  return (
      <dialog className="ev-dialog reference-editor" ref={dialog} onClose={close}
        aria-label={"案例 " + (index + 1) + " 参考答案"}>
        <h3>案例 {index + 1} · 参考答案</h3>
        <p>编号或类别请选择文字。金额、数量可以选数字。应用后将替换本题的参考答案。</p>
        {fields.map((field, i) => {
          const set = (part: Partial<ReferenceField>) => {
            edit(fields.map((v, j) => i === j ? { ...v, ...part } : v));
            fail("");
          };
          return (
            <div className="reference-field" key={i}>
              <label>字段名称
                <input className="input" value={field.key} onChange={(e) => set({ key: e.target.value })} />
              </label>
              <label>类型
                <select className="input" value={field.type} onChange={(e) => set({
                  type: e.target.value as ReferenceField["type"], value: "",
                })}>
                  {Object.entries(types).map(([key, name]) => <option key={key} value={key}>{name}</option>)}
                </select>
              </label>
              <label>参考值
                {field.type === "boolean" ? (
                  <select className="input" value={field.value} onChange={(e) => set({ value: e.target.value })}>
                    <option value="">请选择</option><option value="true">是</option><option value="false">否</option>
                  </select>
                ) : (
                  <input className="input" value={field.value} disabled={field.type === "null"}
                    inputMode={field.type === "number" ? "decimal" : "text"}
                    onChange={(e) => set({ value: e.target.value })} />
                )}
              </label>
              <button className="ev-link" disabled={fields.length === 1} type="button"
                onClick={() => { edit(fields.filter((_, j) => j !== i)); fail(""); }}>移除</button>
            </div>
          );
        })}
        {error && <p className="form-error" role="alert">{error}</p>}
        <div className="preview-action">
          <button className="ev-link" type="button" onClick={() => edit([...fields, emptyField])}>＋ 添加字段</button>
          <div className="ev-actions">
            <button className="btn" type="button" onClick={() => dialog.current?.close()}>取消</button>
            <button className="btn primary" type="button" onClick={() => {
              try {
                save(referenceAnswer(fields));
                dialog.current?.close();
              } catch (e) {
                fail((e as Error).message);
              }
            }}>应用到本题</button>
          </div>
        </div>
      </dialog>
  );
}

export function CaseEditor({ cases, change }: { cases: Cases; change: (v: Cases) => void }) {
  const { rows, grader } = cases;
  const [error, fail] = useState("");
  const [editing, edit] = useState<number>();
  const patch = (v: Partial<Cases>) => {
    fail("");
    change({ ...cases, ...v });
  };
  function replace(v: Cases) {
    const message = cases.partitions && !v.partitions
      ? "新案例没有预留分区，替换后将全部用于初评。确认替换？"
      : "用新案例及其分区替换当前手填内容？";
    if (rows.some((row) => Object.values(row).some(Boolean)) && !window.confirm(message)) return;
    fail("");
    change(v);
  }
  async function load(file: File) {
    try {
      replace(await casesFromFile(file));
    } catch (e) {
      fail(
        (e as Error).message.startsWith("案例")
          ? (e as Error).message
          : "请使用本页导出的案例文件（.json，最多 2 MiB）。",
      );
    }
  }
  function download() {
    try {
      const file = fileFromCases(cases);
      const a = document.createElement("a");
      a.href = URL.createObjectURL(file);
      a.download = "cases.json";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      fail("");
    } catch (e) {
      fail((e as Error).message);
    }
  }
  return (
    <div className="case-editor">
      <div className="ev-line">
        <label>
          怎样算通过？
          <select
            className="input"
            aria-label="评分方式"
            value={grader}
            onChange={(e) => patch({ grader: e.target.value as Grader })}
          >
            {Object.entries(grading).map(([id, name]) => (
              <option key={id} value={id}>
                {name}
              </option>
            ))}
          </select>
        </label>
        {grader === "numeric" && (
          <label>
            允许误差 ±
            <input
              className="input"
              type="number"
              min="0"
              step="any"
              value={cases.tolerance}
              onChange={(e) => patch({ tolerance: e.target.value })}
            />
          </label>
        )}
        <div className="ev-actions">
          <button
            type="button"
            className="ev-link"
            onClick={() => replace({ grader, tolerance: cases.tolerance, rows: [example(grader)] })}
          >
            填入示例
          </button>
          <label className="skill-upload">
            导入案例
            <input
              aria-label="导入案例"
              type="file"
              accept=".json"
              onChange={(e) => {
                const f = e.target.files?.[0];
                e.target.value = "";
                if (f) void load(f);
              }}
            />
          </label>
          <button type="button" className="ev-link" onClick={download}>
            下载数据集
          </button>
        </div>
      </div>
      <p className="muted">{hints[grader]} 初评只发送题面与输入，参考答案和规则留在本地。</p>
      {rows.map((row, i) => {
        function set(k: keyof Row, v: string) {
          patch({ rows: rows.map((r, j) => (i === j ? { ...r, [k]: v } : r)) });
        }
        return (
          <div key={i} className="test-case-input" data-case={i+1}>
            <div className="ev-line">
              <b>案例 {i + 1}</b>
              {grader === "strict_json" && (
                <button type="button" className="ev-link" onClick={() => edit(i)}>按字段填写</button>
              )}
              <label>
                业务分组{!cases.partitions && "（可选）"}
                <input
                  className="input"
                  aria-label={"业务分组" + (i + 1)}
                  placeholder="同一案例的变体填同一组"
                  value={row.family}
                  onChange={(e) => set("family", e.target.value)}
                />
              </label>
              {rows.length > 1 && (
                <button
                  type="button"
                  className="ev-link"
                  onClick={() => patch({ rows: rows.filter((_, j) => j !== i) })}
                >
                  删除此条
                </button>
              )}
            </div>
            <div className="grid two">
              <label>
                给模型的问题或材料
                <textarea
                  className="textarea"
                  aria-label={"案例输入" + (i + 1)}
                  placeholder={prompts[grader][0]}
                  value={row.question}
                  onChange={(e) => set("question", e.target.value)}
                />
              </label>
              {grader !== "rules" ? (
                <label>
                  参考答案
                  <textarea
                    className="textarea"
                    aria-label={"参考答案" + (i + 1)}
                    placeholder={prompts[grader][1]}
                    value={row.answer}
                    onChange={(e) => set("answer", e.target.value)}
                  />
                </label>
              ) : (
                <div className="rule-fields">
                  <label>
                    必须包含
                    <textarea
                      className="textarea"
                      placeholder="每行一个词"
                      value={row.required}
                      onChange={(e) => set("required", e.target.value)}
                    />
                  </label>
                  <label>
                    不得出现
                    <textarea
                      className="textarea"
                      placeholder="每行一个词"
                      value={row.forbidden}
                      onChange={(e) => set("forbidden", e.target.value)}
                    />
                  </label>
                  <label>
                    最多字符数
                    <input
                      type="number"
                      className="input"
                      min="1"
                      value={row.limit}
                      onChange={(e) => set("limit", e.target.value)}
                    />
                  </label>
                </div>
              )}
            </div>
          </div>
        );
      })}
      {editing !== undefined && grader === "strict_json" && rows[editing] && (
        <ReferenceEditor index={editing} row={rows[editing]} previous={rows[editing - 1]}
          close={() => edit(undefined)}
          save={(answer) => patch({ rows: rows.map((r, i) => i === editing ? { ...r, answer } : r) })} />
      )}
      <button type="button" className="btn" onClick={() => patch({ rows: [...rows, { ...blank }] })}>
        ＋ 添加案例
      </button>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

export function Datasets({ start }: { start: (target: "prompt" | "skill", cases: Cases) => void }) {
  const [cases, change] = useState(initialCases);
  const [error, fail] = useState("");
  function proceed(target: "prompt" | "skill") {
    try {
      dataset(cases);
      start(target, cases);
    } catch (e) {
      fail((e as Error).message);
    }
  }
  return (
    <section className="ev">
      <p className="entry-intro">
        填好案例和通过条件，就可以带到评测页。草稿不会自动保存，想留到下次使用请下载案例。
      </p>
      <div className="card task-form br-form">
        <CaseEditor
          cases={cases}
          change={(v) => {
            fail("");
            change(v);
          }}
        />
        {error && (
          <p role="alert" className="form-error">
            {error}
          </p>
        )}
        <div className="preview-action">
          <button type="button" className="btn primary" onClick={() => proceed("prompt")}>
            用于 Prompt 评测
          </button>
          <button type="button" className="btn" onClick={() => proceed("skill")}>
            用于 Skill 评测
          </button>
        </div>
        <details>
          <summary>批量核对字段或已有答卷</summary>
          <p>按模板准备 Excel，返回工作台选择评测对象后上传。</p>
          <div className="ev-actions">
            <a href="/api/evaluations/excel/automatic" download>
              字段核对模板
            </a>
            <a href="/api/evaluations/excel/review" download>
              双版本答卷模板
            </a>
          </div>
        </details>
      </div>
    </section>
  );
}
