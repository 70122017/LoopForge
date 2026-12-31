import { useState } from "react";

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
  strict_json: "适合信息提取。比较每个字段的名称、类型和值，要求模型返回单层 JSON 对象。",
  json: "适合含列表或嵌套字段的输出。忽略对象的键顺序，保留列表顺序。",
};
type Row = { question: string; answer: string; required: string; forbidden: string; limit: string };
export type Cases = { grader: Grader; tolerance: string; rows: Row[] };
const blank: Row = { question: "", answer: "", required: "", forbidden: "", limit: "" };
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
function expected(row: Row, g: Grader, i: number) {
  const error = (message: string) => new Error("案例 " + (i + 1) + " · " + message);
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
        family: "manual",
        prompt: row.question,
        input: {},
        expected: expected(row, cases.grader, i),
        should_trigger: true,
      }).replace(/[\u0085\u2028\u2029]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0")),
    )
    .join("\n");
}
export function CaseEditor({ cases, change }: { cases: Cases; change: (v: Cases) => void }) {
  const { rows, grader } = cases;
  const [error, fail] = useState("");
  const patch = (v: Partial<Cases>) => {
    fail("");
    change({ ...cases, ...v });
  };
  function replace(v: Cases) {
    if (rows.some((row) => Object.values(row).some(Boolean)) && !window.confirm("用新案例替换当前手填内容？"))
      return;
    fail("");
    change(v);
  }
  async function load(file: File) {
    try {
      if (file.size > 2097152) throw Error("文件超过 2 MiB");
      const raw = JSON.parse(await file.text());
      if (
        raw?.version !== 1 ||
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
        rows: raw.rows.map((r: Row) => {
          const row = { ...blank };
          for (const k of Object.keys(row) as (keyof Row)[]) {
            if (typeof r[k] !== "string") throw Error();
            row[k] = r[k];
          }
          return row;
        }),
      };
      dataset(v);
      replace(v);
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
      dataset(cases);
      const rows = cases.rows.map((r) =>
        cases.grader === "rules"
          ? { ...r, answer: "" }
          : { ...blank, question: r.question, answer: r.answer },
      );
      const file = new Blob([JSON.stringify({ version: 1, ...cases, rows }, null, 2)], {
        type: "application/json",
      });
      if (file.size > 2097152) throw Error("数据集超过 2 MiB，请拆分后下载。");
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
            onClick={() => replace({ ...cases, rows: [example(grader)] })}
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
      <p className="muted">{hints[grader]} 参考答案和规则不会发送给模型。</p>
      {rows.map((row, i) => {
        function set(k: keyof Row, v: string) {
          patch({ rows: rows.map((r, j) => (i === j ? { ...r, [k]: v } : r)) });
        }
        return (
          <div key={i} className="test-case-input">
            <div className="ev-line">
              <b>案例 {i + 1}</b>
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
