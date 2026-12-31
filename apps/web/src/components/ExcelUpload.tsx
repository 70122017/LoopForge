import { sessionHeaders } from "../hooks/session";
import { useState } from "react";
import type { PartitionMap } from "./CasePartitions";

export type BusinessSheet = {
  cases: number;
  dataset: string;
  repeats: number;
  pairs: { case: string; repeat: number; V1: string; V2: string }[];
  fields: Record<string, string[]>;
  partitions?: PartitionMap;
};

export async function readSheet(file: File, kind: "review" | "automatic", allowPartitions?: boolean): Promise<BusinessSheet>;
export async function readSheet(file: File, kind: "dataset" | "answers"): Promise<{ text: string }>;
export async function readSheet(file: File, kind: string, allowPartitions = false) {
  if (file.size > 2097152) throw Error("Excel 文件超过 2 MiB");
  const res = await fetch("/api/evaluations/excel/" + kind, {
    method: "POST",
    headers: sessionHeaders(),
    body: file,
  });
  if (res.status === 401) window.dispatchEvent(new Event("lf-expired"));
  const data = await res.json();
  if (!res.ok) throw Error(data.detail || "工作簿解析失败");
  if (data.partitions && !allowPartitions)
    throw Error("这份表含预留分区。补题时请只上传当前分区的案例，并移除分区列。");
  return data;
}

export default function ExcelUpload({
  kind,
  load,
}: {
  kind: "dataset" | "answers";
  load: (value: string) => void;
}) {
  const [error, fail] = useState("");
  const [busy, setBusy] = useState(false);
  const url = "/api/evaluations/excel/" + kind;
  async function upload(file: File) {
    setBusy(true);
    fail("");
    try {
      load((await readSheet(file, kind)).text);
    } catch (e) {
      fail((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="ev-actions">
      <a href={url} download>
        下载 .xlsx 模板
      </a>
      <label className="btn file-link">
        {busy ? "读取中…" : "上传 .xlsx"}
        <input
          type="file"
          aria-label={"xlsx-" + kind}
          className="review-upload"
          accept=".xlsx"
          disabled={busy}
          onChange={(e) => {
            const f = e.target.files?.[0];
            e.target.value = "";
            if (f) void upload(f);
          }}
        />
      </label>
      <span>读取后请核对下方内容，再确认填入。</span>
      {error && (
        <p role="alert" className="form-error">
          {error}
        </p>
      )}
    </div>
  );
}
