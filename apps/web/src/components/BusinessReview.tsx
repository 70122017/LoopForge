import { useState } from "react";

export const kinds = { error: "任意错误", high: "偏高", low: "偏低" };
export const priorities = { watch: "关注", critical: "重点" };
export type Risk = {
  name: string;
  field: string;
  kind: keyof typeof kinds;
  priority: keyof typeof priorities;
  where: string;
  equals: string;
};
type Side = {
  passed: boolean;
  values: Record<string, string>;
  status: Record<string, string>;
  invalid: string | null;
  invalid_reason: string;
};
type Hit = { name: string; before: boolean | null; after: boolean | null };
type Pair = { case: string; repeat: number; before: Side; after: Side; hits: Hit[] };
export type ReviewData = {
  rules: Risk[];
  references: Record<string, Record<string, string>>;
  questions: Record<string, { prompt: string; inputs: Record<string, string> }>;
  pairs: Pair[];
};

export const reasons: Record<string, string> = {
  correct: "正确",
  missing: "缺失",
  extra: "多余",
  wrong_type: "类型不符",
  wrong_value: "值不符",
  invalid_object: "格式无效",
  high: "偏高",
  low: "偏低",
};
const tests = {
  适用: (_: Hit) => true,
  原稿: (h: Hit) => h.before === true,
  第二稿: (h: Hit) => h.after === true,
  新增: (h: Hit) => h.before === false && h.after === true,
  消除: (h: Hit) => h.before === true && h.after === false,
  无法判断: (h: Hit) => h.before === null || h.after === null,
};
const columns = Object.keys(tests) as (keyof typeof tests)[];
const outcome = (p: Pair) =>
  p.before.passed ? (p.after.passed ? "均正确" : "误伤") : p.after.passed ? "修复" : "均错误";
const own = (obj: Record<string, string>, key: string) =>
  Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : undefined;

export function display(value?: string) {
  return value === undefined ? "—" : value === "true" ? "是" : value === "false" ? "否" : value;
}

function Answer({ side, field }: { side: Side; field: string }) {
  const state = own(side.status, field);
  return (
    <td>
      {display(own(side.values, field))}{" "}
      {state && <small className={state === "correct" ? "good" : "bad"}>{reasons[state] ?? state}</small>}
    </td>
  );
}

function Fields({ pair: p, data }: { pair: Pair; data: ReviewData }) {
  const ref = data.references[p.case];
  const fields = new Set([
    ...Object.keys(ref),
    ...Object.keys(p.before.status),
    ...Object.keys(p.after.status),
  ]);
  return (
    <div className="br-detail">
      <h4>
        {p.case} · 第 {p.repeat} 遍 · {outcome(p)}
      </h4>
      <div className="ev-actions">
        {p.hits.map((hit) => {
          const state = tests.无法判断(hit)
            ? "无法判断"
            : tests.新增(hit)
              ? "新增"
              : tests.消除(hit)
                ? "消除"
                : hit.after
                  ? "仍有"
                  : "";
          return (
            state && (
              <strong
                key={hit.name}
                className={hit.after ? "bad" : hit.before && !tests.无法判断(hit) ? "good" : "muted"}
              >
                {state} · {hit.name}
              </strong>
            )
          );
        })}
      </div>
      <p>{data.questions[p.case].prompt}</p>
      {Object.entries(data.questions[p.case].inputs).map(([key, value]) => (
        <p key={key}>
          <strong>{key}</strong>　{value}
        </p>
      ))}
      <div className="br-scroll">
        <table>
          <thead>
            <tr>
              <th>字段</th>
              <th>参考值</th>
              <th>原稿</th>
              <th>第二稿</th>
              <th>变化</th>
            </tr>
          </thead>
          <tbody>
            {[...fields].map((field) => {
              const a = own(p.before.status, field);
              const b = own(p.after.status, field);
              const fixed = (b === "correct" && a !== "correct") || (a === "extra" && !b);
              const lost = (a === "correct" && b !== "correct") || (b === "extra" && !a);
              return (
                <tr key={field}>
                  <td>{field}</td>
                  <td>{display(own(ref, field))}</td>
                  <Answer side={p.before} field={field} />
                  <Answer side={p.after} field={field} />
                  <td className={lost ? "bad" : fixed ? "good" : ""}>
                    {lost ? "新增错误" : fixed ? "已修复" : b === "correct" ? "保持正确" : "仍有错误"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {[p.before, p.after].map(
        (s, i) =>
          s.invalid !== null && (
            <details key={i}>
              <summary>
                {i ? "第二稿" : "原稿"} · {s.invalid_reason} · 查看原始答卷
              </summary>
              <pre>{s.invalid}</pre>
            </details>
          ),
      )}
      <small>带引号为文本，是／否为布尔值。整题通过要求全部字段、值和类型正确，无多余字段。</small>
    </div>
  );
}

export default function BusinessReview({ data }: { data: ReviewData }) {
  const [risk, select] = useState<{ name: string; col: keyof typeof tests }>();
  const [query, search] = useState("");
  const [filter, show] = useState("全部");
  const [active, choose] = useState<Pair>();
  const matches = data.pairs.filter(
    (p) =>
      (!risk || p.hits.some((h) => h.name === risk.name && tests[risk.col](h))) &&
      (filter === "全部" || filter === outcome(p)) &&
      p.case.includes(query.trim().toLowerCase()),
  );
  const current = active && matches.includes(active) ? active : matches[0];
  return (
    <section className="br-review">
      {data.rules.length > 0 && (
        <>
          <h3>业务风险 · 按题次核对</h3>
          <p>
            点击数字查看对应答卷。新增、消除仅统计两稿都能判断的题次。偏高或偏低遇到缺失、类型或格式错误时标为无法判断。
          </p>
          <div className="br-scroll">
            <table className="br-risks">
              <thead>
                <tr>
                  <th>风险与适用条件</th>
                  {columns.map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.rules.map((r) => {
                  const hits = data.pairs.flatMap((p) => p.hits.filter((h) => h.name === r.name));
                  return (
                    <tr key={r.name}>
                      <td>
                        <strong className={r.priority === "critical" ? "bad" : ""}>
                          {priorities[r.priority]} · {r.name}
                        </strong>
                        <br />
                        <small>
                          {r.field} · {kinds[r.kind]}
                          {r.where && " · 参考" + r.where + " = " + display(r.equals)}
                        </small>
                      </td>
                      {columns.map((col) => {
                        const count = hits.filter(tests[col]).length;
                        return (
                          <td key={col}>
                            <button
                              className="btn"
                              disabled={!count}
                              aria-label={r.name + col}
                              aria-pressed={risk?.name === r.name && risk.col === col}
                              onClick={() => {
                                select({ name: r.name, col });
                                search("");
                                show("全部");
                                choose(undefined);
                              }}
                            >
                              {count}
                            </button>
                          </td>
                        );
                      })}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      <div className="ev-line ev-space">
        <h3>
          逐题复核 · {matches.length} / {data.pairs.length} 对
        </h3>
        {risk && (
          <button className="btn" onClick={() => select(undefined)}>
            {risk.name} · {risk.col}　× 清除风险筛选
          </button>
        )}
        <input
          className="input"
          type="search"
          aria-label="查找题号"
          placeholder="查找题号"
          value={query}
          onChange={(e) => search(e.target.value)}
        />
      </div>
      <div className="ev-actions">
        {["全部", "误伤", "修复", "均错误", "均正确"].map((k) => (
          <button key={k} className="btn" aria-pressed={filter === k} onClick={() => show(k)}>
            {k}
          </button>
        ))}
      </div>
      {!current ? (
        <p>没有匹配的答卷，请调整筛选。</p>
      ) : (
        <div className="br-pairs">
          <div className="br-options">
            {matches.map((p) => (
              <button
                key={p.case + ":" + p.repeat}
                className="btn"
                aria-pressed={p === current}
                onClick={() => choose(p)}
              >
                {p.case} · 第 {p.repeat} 遍 · {outcome(p)}
              </button>
            ))}
          </div>
          <Fields key={current.case + ":" + current.repeat} pair={current} data={data} />
        </div>
      )}
    </section>
  );
}
