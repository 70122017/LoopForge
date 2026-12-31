import { useState } from "react";
import { request, useQuery } from "../hooks/evaluation";
import { rememberRun } from "./RunPicker";
import { useTaskBasics } from "./TaskBasics";

type Catalog = {
  items: { id: string; instruction: string; basis: string }[];
  calculator: string | null;
};
type Plan = {
  plan_id: string;
  seal: string;
  preview: {
    project_id: number;
    name: string;
    ids: string[];
    cases: number;
    planned: number;
  };
};
const endpoint = "/api/evaluations/workbooks";

export default function WorkbookForm() {
  const task = useTaskBasics();
  const catalog = useQuery<Catalog>(endpoint);
  const [selected, choose] = useState<string[]>([]);
  const [plan, freeze] = useState<Plan>();
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  const items = catalog.data?.items ?? [];
  const all = selected.length === items.length;
  const calculator = catalog.data?.calculator;

  function invalidate() {
    freeze(undefined);
    fail("");
  }

  async function submit() {
    wait(true);
    fail("");
    try {
      if (!plan) {
        const result = await request<Plan>(endpoint + "/preview", { ...task.details(), ids: selected });
        await task.assign(result.preview.project_id);
        freeze(result);
      } else {
        const { run_id } = await request<{ run_id: number }>("/api/evaluations/runs", {
          plan_id: plan.plan_id, seal: plan.seal, evidence_jsonl: "",
        });
        rememberRun(run_id);
        window.location.hash = "monitor/" + run_id;
      }
    } catch (e) {
      fail((e as Error).message);
    } finally {
      wait(false);
    }
  }

  return (
    <div className="ev">
      <p className="entry-intro">
        用 SpreadsheetBench 公开开发题实际生成 Excel 文件。每道题交付两份工作簿，分别检查指定区域的值、公式重算与格式。
        全程离线，不调用模型。这里只运行已核验的样例，无需上传 Excel 题单或代码。
      </p>
      <fieldset className="card task-form br-form" disabled={busy} onChange={invalidate}>
        {task.inputs}
        <div className="ev-line form-step">
          <h3>选择工作簿</h3>
          {!!items.length && (
            <div className="ev-actions">
              <span>已选 {selected.length} / {items.length} 题</span>
              <button className="ev-link" onClick={() => {
                invalidate();
                choose(all ? [] : items.map(item => item.id));
              }}>{all ? "取消全选" : "全选"}</button>
            </div>
          )}
        </div>
        {catalog.error ? <div role="alert">
          {catalog.error.message} <button className="btn" onClick={catalog.retry}>重新读取工作簿</button>
        </div> : !catalog.data ? <p role="status">正在核对本地开发集…</p> :
          <div className="workbook-list">
            {items.map(({ id, basis, instruction }) => (
              <div key={id}>
                <label>
                  <input type="checkbox" name="ids" value={id} aria-label={"选择 " + id}
                    checked={selected.includes(id)}
                    onChange={e => choose(e.target.checked ? [...selected, id] : selected.filter(x => x !== id))} />
                  <b>{id}</b> {basis}
                </label>
                <details>
                  <summary>查看原题</summary>
                  <p lang="en">{instruction}</p>
                </details>
              </div>
            ))}
          </div>
        }
        {error && <p role="alert" className="form-error">{error}</p>}
        {busy && <p role="status">{plan ? "正在提交…" : "正在核对执行计划…"}</p>}
        {plan && <div className="ev-facts">
          <strong>{plan.preview.name} · {plan.preview.cases} 题 × 2 版 · {plan.preview.planned} 份交付</strong>
          <span>题号 {plan.preview.ids.join("、")}</span>
          <span>{calculator ? "本站重算引擎 " + calculator : "本站未检测到重算引擎。"} 以实际执行环境为准。</span>
        </div>}
        <div className="preview-action">
          <small>V1 原样另存 · V2 固定解题脚本 · 费用 ¥0</small>
          <button className="btn primary" disabled={!items.length || !selected.length} onClick={submit}>
            {plan ? "确认执行" : "预览工作簿任务"}
          </button>
        </div>
      </fieldset>
    </div>
  );
}
