import ExcelUpload from "./ExcelUpload";
import { useState } from "react";
import { arm, Plan } from "../hooks/evaluation";

type Row = Omit<Plan["template"][number], "answer"> & { answer: string | null; load_skill?: boolean | null };
function asRows(text: string, plan: Plan): Row[] | null {
  if (!text.trim()) return plan.template;
  try {
    const key = (r: Row) => JSON.stringify([r.case, r.candidate, r.repeat, r.contract]);
    const lines = text
      .trim()
      .split(/\r?\n/)
      .map((l) => JSON.parse(l) as Row);
    const values = new Map(lines.map((r) => [key(r), r]));
    if (
      lines.length !== plan.template.length ||
      values.size !== lines.length ||
      !plan.template.every((t) => values.has(key(t)))
    )
      return null;
    const rows = plan.template.map((t) => values.get(key(t))!);
    if (rows.some((r) => r.answer !== null && typeof r.answer !== "string")) return null;
    return rows;
  } catch {
    return null;
  }
}

export default function AnswerGrid({
  plan,
  text,
  update,
  dataset,
}: {
  plan: Plan;
  text: string;
  update: (value: string) => void;
  dataset: string;
}) {
  const [page, go] = useState(0);
  const [notice, warn] = useState("");
  const [paste, setPaste] = useState("");
  const rows = asRows(text, plan);
  const sim = plan.preview.mode === "simulation";
  function save(data: Row[]) {
    update(data.map((x) => JSON.stringify(x)).join("\n"));
    warn("");
  }
  const questions = new Map(
    dataset
      .trim()
      .split(/\r?\n/)
      .map((line) => {
        const q = JSON.parse(line);
        return [q.id, q.prompt];
      }),
  );
  if (!rows)
    return <p role="alert">现有答卷与模板不一致。请修正下方 JSONL，或先下载备份后清空答卷，再使用表格。</p>;
  const offset = page * 8;
  function apply() {
    if (!rows) return;
    // Match by explicit identity; never align external rows by position.
    const data = new Map<string, string>();
    for (const [i, l] of paste.trimEnd().split(/\r?\n/).entries()) {
      const cells = l.split("\t");
      if (i === 0 && l === "题号\t组别\t遍次\t答卷") continue;
      const k = JSON.stringify(cells.slice(0, 3));
      if (cells.length !== 4 || data.has(k) || !cells[3].trim()) {
        warn("第 " + (i + 1) + " 行列数不对、重复或缺少答卷。");
        return;
      }
      data.set(k, cells[3]);
    }
    const draft = rows.map((r) => ({
      ...r,
      answer: data.get(JSON.stringify([r.case, r.candidate, String(r.repeat)])) ?? null,
    }));
    if (draft.some((r) => r.answer === null) || draft.length !== data.size) {
      warn("请核对题号、组别与遍次，必须完整覆盖计划。原答卷未改动。");
      return;
    }
    if (text && !confirm("将替换当前答卷，请确认已备份。")) return;
    save(draft);
    setPaste("");
  }
  return (
    <details className="ev-grid">
      <summary>
        表格填答 · 已填{" "}
        {rows.filter((r) => r.answer !== null && (!sim || typeof r.load_skill === "boolean")).length} /{" "}
        {rows.length}
      </summary>
      <p className="muted">直接粘贴原始输出，例如 {'{"合计箱数":43}'}。题号、组别和校验信息由系统保存。</p>
      {!sim && (
        <details>
          <summary>从 Excel 批量粘贴或上传 .xlsx</summary>
          <ExcelUpload
            kind="answers"
            load={(v) => {
              setPaste(v);
              warn("");
            }}
          />
          <p>
            复制四列单行文本，依次为题号、组别代码、遍次、答卷。按编号匹配，支持乱序。请以文本格式粘贴，含换行或制表符的答卷用下方逐格录入。
          </p>
          <a
            className="ev-link"
            download="answers.tsv"
            href={
              "data:text/tab-separated-values;charset=utf-8," +
              encodeURIComponent(
                "\uFEFF题号\t组别\t遍次\t答卷\n" +
                  rows.map((r) => [r.case, r.candidate, r.repeat, ""].join("\t")).join("\n"),
              )
            }
          >
            下载 Excel 可打开的空白表格
          </a>
          <textarea
            className="textarea"
            aria-label="批量粘贴"
            value={paste}
            placeholder={"题号\t组别\t遍次\t答卷"}
            onChange={(e) => setPaste(e.target.value)}
          />
          <button className="btn" onClick={apply}>
            核对并填入全部答卷
          </button>
          {notice && <p role="alert">{notice}</p>}
        </details>
      )}
      <div className="ev-scroll">
        <table>
          <thead>
            <tr>
              <th>题号与题目</th>
              <th>组别</th>
              <th>遍次</th>
              {sim && <th>加载 Skill</th>}
              <th>原始答卷</th>
            </tr>
          </thead>
          <tbody>
            {rows.slice(offset, offset + 8).map((r, i) => {
              function set(changes: Partial<Row>) {
                const next = rows!.slice();
                next[offset + i] = { ...r, ...changes };
                save(next);
              }
              return (
                <tr key={offset + i}>
                  <td>
                    <details>
                      <summary>{r.case}</summary>
                      {questions.get(r.case)}
                    </details>
                  </td>
                  <td>{r.candidate ? arm(r.candidate) : "共用"}</td>
                  <td>{r.repeat ?? "各遍"}</td>
                  {sim && (
                    <td>
                      <select
                        aria-label={"加载 " + (offset + i + 1)}
                        className="input"
                        value={r.load_skill == null ? "" : String(r.load_skill)}
                        onChange={(e) =>
                          set({ load_skill: e.target.value ? e.target.value === "true" : null })
                        }
                      >
                        <option value="">请选择</option>
                        <option value="true">加载</option>
                        <option value="false">跳过</option>
                      </select>
                    </td>
                  )}
                  <td>
                    <textarea
                      className="textarea"
                      aria-label={"答卷 " + (offset + i + 1)}
                      rows={2}
                      value={r.answer ?? ""}
                      onChange={(e) => set({ answer: e.target.value })}
                    />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="ev-actions">
        <button className="btn" disabled={!page} onClick={() => go(page - 1)}>
          上页
        </button>
        第 {page + 1} / {Math.ceil(rows.length / 8)} 页
        <button className="btn" disabled={offset + 8 >= rows.length} onClick={() => go(page + 1)}>
          下页
        </button>
      </div>
    </details>
  );
}
