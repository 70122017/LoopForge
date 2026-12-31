import { useState } from "react";
import { arm, label, format, path, query, request, Trial } from "../hooks/evaluation";

type Snapshot = { title: string; records: Trial[]; message: string; link?: string };

function equal(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object" || Array.isArray(a) !== Array.isArray(b))
    return false;
  const fields = Object.entries(a);
  return (
    fields.length === Object.keys(b).length &&
    fields.every(
      ([k, v]) => Object.prototype.hasOwnProperty.call(b, k) && equal(v, (b as Record<string, unknown>)[k]),
    )
  );
}

// Uploaded data never becomes a trusted run. Compare with the verified source on this site.
export async function openSnapshot(file: File): Promise<Snapshot | null> {
  const raw = JSON.parse(await file.text());
  const pair = raw?.schema_version === "evaluation.pair.v1";
  if (!pair && raw?.report?.schema_version !== "evaluation.v1") return null;
  const id = pair ? raw.run_id : raw.report.run_id;
  const t = raw.trials;
  if (
    typeof id !== "string" ||
    !/^(?:[1-9]\d{0,17}|p\d+-[a-z0-9-]+)$/.test(id) ||
    !Array.isArray(t) ||
    !t.length ||
    t.length !== (pair ? raw.comparison?.metrics?.comparable * 2 : raw.report.planned) ||
    new Set(t.map((r) => r?.trial_id)).size !== t.length ||
    t.some(
      (r) =>
        typeof r?.trial_id !== "string" ||
        typeof r.key?.business !== "string" ||
        typeof r.key.case !== "string" ||
        !Number.isInteger(r.key.repeat) ||
        typeof r.variant !== "string" ||
        typeof r.passed !== "boolean",
    )
  )
    throw Error("归档题次缺失、重复或格式不正确。");
  let args = "";
  const c = raw.comparison;
  if (pair) {
    const { before, after, policy, business, skill_arm } = c;
    args = query({
      before,
      after,
      policy: policy || "",
      business: business || "",
      skill_arm: skill_arm || "",
      flag: raw.flag || "",
    });
  }
  const title = pair
    ? String(c.before) +
      " → " +
      String(c.after) +
      " · " +
      (c.business || "全部业务") +
      " · " +
      (c.skill_arm || c.policy || "同条件")
    : "全部归档";
  const snapshot = { title: "#" + id + " · " + title, records: t };
  let original;
  try {
    original = await request(path(id) + (pair ? "/selection" + args : "/export"));
  } catch {
    return { ...snapshot, message: "未找到可核对的原站记录。仅显示文件内容，不采信成绩。" };
  }
  if (!equal(original, raw))
    return { ...snapshot, message: "文件与原站回执不一致。请核对文件来源，不能作为验收结论。" };
  return {
    ...snapshot,
    message: "已与原站回执逐项核对一致。",
    link: "#" + (pair ? "candidates/" : "report/") + id + args,
  };
}

export function ArchiveFile({ snapshot }: { snapshot: Snapshot }) {
  const [page, change] = useState(0);
  const { records, link } = snapshot;
  return (
    <div className="ev">
      <h3>
        {snapshot.title} · {records.length} 题次
      </h3>
      <p className={link ? "good" : "bad"}>{snapshot.message}</p>
      {link && (
        <a href={link} className="btn primary">
          打开已核对的报告 →
        </a>
      )}
      {records.slice(page, page + 10).map((t) => (
        <details key={t.trial_id}>
          <summary>
            {label(t.key.business)} · {t.key.case} · 第 {t.key.repeat} 遍 · {arm(t.variant)} ·{" "}
            {t.passed ? "正确" : "错误"}
          </summary>
          <pre>{format(t)}</pre>
        </details>
      ))}
      <div className="ev-actions">
        <button className="btn" disabled={!page} onClick={() => change(page - 10)}>
          上一页
        </button>
        <button className="btn" disabled={page + 10 >= records.length} onClick={() => change(page + 10)}>
          下一页
        </button>
      </div>
    </div>
  );
}
