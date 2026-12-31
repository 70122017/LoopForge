import { writable, useIdentity } from "../Access";
import { useEffect, useState } from "react";
import { archives, Entry, label, path, Progress, useQuery } from "../hooks/evaluation";
import EvaluationMonitor from "./EvaluationMonitor";
import EvaluationResults from "./EvaluationResults";
import { api, RecentRun, type RunInfo } from "../hooks/useApi";

export function lastRun() {
  try {
    return Number(sessionStorage.getItem("loopforge-last-run-id")) || undefined;
  } catch {
    return undefined;
  }
}

export function rememberRun(id: number) {
  try {
    sessionStorage.setItem("loopforge-last-run-id", String(id));
  } catch {}
}

export function useRuns() {
  const [runs, setRuns] = useState<RecentRun[]>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    api
      .listRuns()
      .then((data) => {
        if (active) setRuns(data);
      })
      .catch((e) => {
        if (active) setError(e.message);
      });
    return () => {
      active = false;
    };
  }, []);
  return { runs, error };
}

export const phaseName = (run: RecentRun) => {
  if (run.phase === "created") return "待执行";
  if (run.phase === "failed") return "失败";
  if (run.phase === "paused") return "已暂停";
  if (run.phase === "completed") {
    if (run.run_mode === "evaluate") return "已测评";
    if (run.run_mode === "compare") return "已对比";
    return run.has_candidates ? "已完成" : "仅基线";
  }
  return "进行中";
};

type Props = {
  view: "report" | "candidates" | "monitor";
  requested?: number | string;
  children: (runId: number, info?: RunInfo) => React.ReactNode;
};

function Resolved({
  view,
  children,
  id,
  run,
  onProgress,
}: Props & { id: number; run?: RecentRun; onProgress: (p: Progress) => void }) {
  const { user } = useIdentity();
  const legacy = run && run.run_mode !== "evaluate";
  const status = useQuery<Progress>(legacy ? null : path(id) + "/progress");
  const missing = !run && status.error?.status === 404;
  const [tick, refresh] = useState(0);
  const lookup = useQuery<RunInfo>(missing || (legacy && view !== "candidates") ? "/api/runs/" + id : null, tick);
  const info = lookup.data;
  useEffect(() => {
    if (status.data || info?.source_run_id) rememberRun(id);
  }, [id, status.data, info?.source_run_id]);
  useEffect(() => {
    // A quick iteration can finish before the monitor receives a live event.
    if (view !== "monitor" || !info?.source_run_id || ["completed", "failed", "paused"].includes(info.phase))
      return;
    const timer = window.setTimeout(() => refresh((n) => n + 1), 3000);
    return () => window.clearTimeout(timer);
  }, [info, view]);
  if (missing && lookup.error?.status === 404)
    return (
      <p className="card form-error" role="alert">
        找不到运行 #{id}，请核对运行编号或从最近运行选择。
      </p>
    );
  if (missing && lookup.error)
    return (
      <p role="alert">
        无法核对运行编号{" "}
        <button className="btn" onClick={lookup.retry}>
          重试
        </button>
      </p>
    );
  if (missing && !lookup.data) return <p role="status">正在核对运行编号…</p>;
  if (legacy || status.error?.status === 404)
    return (
      <>
        {lookup.error && (
          <p role="alert">
            无法读取运行状态。<button className="btn" onClick={lookup.retry}>重试</button>
          </p>
        )}
        {info?.source_run_id && (
          <p><a href={"#report/" + info.source_run_id}>← 返回来源评测 #{info.source_run_id}</a></p>
        )}
        {children(id, info)}
      </>
    );
  if (status.error)
    return (
      <p className="card form-error">
        {status.error.message}{" "}
        <button className="btn" onClick={status.retry}>
          重试
        </button>
      </p>
    );
  if (!status.data) return <p role="status">正在读取运行状态…</p>;
  if (view === "monitor" || status.data.state !== "completed")
    return <EvaluationMonitor id={id} initial={status.data} onProgress={onProgress} />;
  return <EvaluationResults view={view} id={String(id)} canIterate={writable(user, status.data.project_id)} />;
}

export default function RunPicker({ view, requested, children }: Props) {
  const can = writable(useIdentity().user);
  const { runs, error } = useRuns();
  const history = useQuery<Entry[]>(typeof requested === "string" ? archives : null);
  const [manualId, setManualId] = useState("");
  const [revision, setRevision] = useState(0);
  const [live, setLive] = useState<Progress>();
  const saved = lastRun();
  const selected =
    requested ||
    runs?.find((r) => r.id === saved)?.id ||
    (view === "monitor" ? runs?.[0]?.id : runs?.find((r) => r.has_report)?.id) ||
    runs?.[0]?.id;
  function choose(id: string) {
    if (!id || (!history.data?.some((a) => a.run_id === id) && !/^[1-9]\d*$/.test(id))) return;
    if (String(selected) === id) setRevision((n) => n + 1);
    else window.location.hash = view + "/" + id;
    setManualId("");
  }
  return (
    <>
      <div className="card lookup-card run-picker">
        <label>
          选择运行
          <select className="input" value={selected || ""} onChange={(e) => choose(e.target.value)}>
            {!selected && <option value="">{runs || error ? "暂无运行" : "读取中…"}</option>}
            {selected &&
              !runs?.some((r) => r.id === selected) &&
              !history.data?.some((a) => a.run_id === selected) && (
                <option value={selected}>#{selected}</option>
              )}
            {!!runs?.length && (
              <optgroup label="最近运行">
                {runs.map((r) => (
                  <option key={r.id} value={r.id}>
                    #{r.id} · {r.task_name || r.run_label} ·{" "}
                    {live?.run_id === r.id ? label(live.stage) : phaseName(r)}
                  </option>
                ))}
              </optgroup>
            )}
            {!!history.data?.length && (
              <optgroup label="评测归档">
                {history.data.map((a) => (
                  <option key={a.run_id} value={a.run_id}>
                    {label(a.run_id)} · {a.planned} 题次
                  </option>
                ))}
              </optgroup>
            )}
          </select>
        </label>
        <form
          className="lookup-actions"
          onSubmit={(e) => {
            e.preventDefault();
            choose(manualId || String(selected || ""));
          }}
        >
          <input
            aria-label="指定运行编号"
            className="input"
            type="number"
            min="1"
            placeholder="运行编号"
            value={manualId}
            onChange={(e) => setManualId(e.target.value)}
          />
          <button className="btn" disabled={!manualId && !selected}>
            {manualId ? "查看" : "刷新"}
          </button>
        </form>
      </div>
      {(error || history.error) && <p className="form-error">{error || history.error?.message}</p>}
      {!selected && runs?.length === 0 && (
        <p className="card">
          还没有运行记录。{can && <a href="#dashboard">新建评测</a>}　<a href="#examples">查看使用示例</a>
        </p>
      )}
      {selected && (
        <div key={selected + "-" + revision}>
          {typeof selected === "number" ? (
            <Resolved
              onProgress={setLive}
              id={selected}
              run={runs?.find((r) => r.id === selected)}
              view={view}
            >
              {children}
            </Resolved>
          ) : (
            <EvaluationResults id={selected} view={view === "candidates" ? "candidates" : "report"} />
          )}
        </div>
      )}
    </>
  );
}
