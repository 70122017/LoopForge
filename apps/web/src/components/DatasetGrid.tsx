import ExcelUpload from "./ExcelUpload";
import { useState } from "react";

// Six single-line cells per question. Serialization uses the same JSONL contract as a file upload.
const columns = ["题号", "题族", "题目", "输入 JSON", "参考答案 JSON", "应加载"];
const sample = ["item-01", "count", "计算合计件数", '{"甲":2,"乙":3}', '{"总数":5}', "是"];
const header = columns.join("\t");
function convert(input: string) {
  const seen = new Set<string>();
  const results: string[] = [];
  for (const [index, line] of input
    .replace(/\r?\n$/, "")
    .split(/\r?\n/)
    .entries()) {
    if (index === 0 && line === header) continue;
    const cells = line.split("\t");
    const [id, family, prompt, raw, expected, trigger] = cells;
    const start = "第 " + (index + 1) + " 行";
    if (cells.length !== columns.length) throw Error(start + "需要 6 列，请从表格复制六列单行文本。");
    if (!/^[a-z0-9][a-z0-9_-]*$/.test(id) || seen.has(id)) throw Error(start + "题号重复或格式无效。");
    if (!family.trim() || !prompt.trim()) throw Error(start + "题族、题目不能为空。");
    const json = (text: string, field: string) => {
      try {
        return JSON.parse(text);
      } catch {
        throw Error(start + field + " 无法解析。字符串需要双引号。");
      }
    };
    const data = json(raw, columns[3]);
    if (!data || typeof data !== "object" || Array.isArray(data)) throw Error(start + "输入应为 JSON 对象。");
    if (!["是", "否", "true", "false"].includes(trigger)) throw Error(start + "应加载请填写是或否。");
    seen.add(id);
    results.push(
      JSON.stringify({
        id,
        family,
        prompt,
        input: data,
        expected: json(expected, columns[4]),
        should_trigger: trigger === "是" || trigger === "true",
      }),
    );
  }
  if (!results.length) throw Error("至少需要一道题。");
  return results.join("\n");
}

export default function DatasetGrid({ apply }: { apply: (data: string) => boolean }) {
  const [text, set] = useState("");
  const [error, report] = useState("");
  return (
    <details>
      <summary>从 Excel 粘贴题单或上传 .xlsx</summary>
      <p>
        按下面的顺序复制六列，不需要手写 JSONL。每个单元格一行，输入与参考答案使用 JSON。确认后写入题单草稿。
      </p>
      <ExcelUpload
        kind="dataset"
        load={(v) => {
          set(v);
          report("");
        }}
      />
      <div className="ev-scroll">
        <table>
          <thead>
            <tr>
              {columns.map((c) => (
                <th key={c}>{c}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            <tr>
              {sample.map((c) => (
                <td key={c}>{c}</td>
              ))}
            </tr>
          </tbody>
        </table>
      </div>
      <textarea
        className="textarea"
        aria-label="粘贴题单"
        placeholder={header}
        value={text}
        onChange={(e) => set(e.target.value)}
      />
      <button
        className="btn"
        onClick={() => {
          try {
            const value = convert(text);
            if (apply(value)) {
              report("");
              set("");
            }
          } catch (e) {
            report((e as Error).message);
          }
        }}
      >
        生成题单
      </button>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
    </details>
  );
}
