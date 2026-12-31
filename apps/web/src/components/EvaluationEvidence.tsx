import { params, useScope } from "../hooks/reportScope";
import { useEffect, useRef, useState } from "react";
import {
  arm,
  Detail,
  Evaluation,
  format,
  label,
  money,
  Page,
  path,
  query,
  Trial,
  useQuery,
} from "../hooks/evaluation";

export function Status({ error, retry }: { error?: Error; retry: () => void }) {
  return error ? (
    <p role="alert" className="form-error">
      读取失败 · {error.message}{" "}
      <button className="btn" onClick={retry}>
        重试
      </button>
    </p>
  ) : (
    <p role="status" className="muted">
      正在核对评测记录…
    </p>
  );
}
export function Options({ items, groups = false }: { items: string[]; groups?: boolean }) {
  return (
    <>
      {items.map((k) => (
        <option key={k} value={k}>
          {groups ? arm(k) : label(k)}
        </option>
      ))}
    </>
  );
}
export function Badge({ ok }: { ok: boolean }) {
  return <span className={ok ? "good" : "bad"}>{ok ? "正确" : "错误"}</span>;
}
function trace(d: Detail) {
  return {
    账本: d.ledger,
    请求序号: d.call_numbers,
    用量: d.usage,
    轨迹: d.trace,
    文件: d.file_sha256,
    输入: d.input_sha,
    评分器: d.grader_sha,
    Skill路由: d.route,
    执行: d.execution,
    交付: d.delivery,
    附加评语: d.assessments,
  };
}
function Evidence({ id, trial, children }: { id: string; trial: string; children?: React.ReactNode }) {
  const state = useQuery<Detail>(path(id) + "/trials/" + trial);
  const d = state.data;
  if (!d) return <Status {...state} />;
  return (
    <article>
      <div className="ev-line">
        <h3>
          {arm(d.variant)} {d.variant !== d.key.candidate && "· " + arm(d.key.candidate)}
        </h3>
        {d.delivery?.status === "missing_file" ? <span className="bad">未交付</span> : <Badge ok={d.passed} />}
      </div>
      <p className="muted">
        {label(d.key.business)} · {d.key.case} · 第 {d.key.repeat} 遍
        {d.route && (d.positive ? " · 应触发" : " · 无需触发")}
      </p>
      <details>
        <summary>题目与输入 · {d.family}</summary>
        <p>{d.prompt}</p>
        <pre>{format(d.input)}</pre>
      </details>
      <div className="ev-actions">
        {Object.entries(d.fields).map(([k, v]) => (
          <span key={k} className={"tag " + (v === "correct" ? "good" : "bad")}>
            {k} · {label(v)}
          </span>
        ))}
        {d.extra.map((k) => (
          <span className="tag bad" key={k}>
            多余 · {k}
          </span>
        ))}
      </div>
      <h4>{d.execution ? "实际交付文件" : "原始答卷"}</h4>
      {d.delivery?.status === "missing_file"
        ? <p className="bad">无文件，不能用最终回复代替交付。</p>
        : <pre>{d.answer || "（空答卷）"}</pre>}
      {d.delivery && (
        <>
          <h4>最终回复 · {label(d.delivery.status)}</h4>
          <pre>{d.final_reply || "无可核对的回复"}</pre>
          {Object.keys(d.delivery.conflicts || {}).length > 0 && (
            <pre className="bad">{format(d.delivery.conflicts)}</pre>
          )}
        </>
      )}
      {children}
      {d.route && (
        <p>
          Skill · {label(d.route.outcome)}　{label(d.route.timing)}　尝试 {d.route.attempts} / 加载{" "}
          {d.route.loads}
        </p>
      )}
      {d.execution && (
        <>
          <h4>工具顺序 · {label(d.execution.readback)}</h4>
          {d.events.map((e, i) => (
            <div className="ev-event" key={i}>
              <span>#{e.turn}</span>
              <code>
                {e.tool} {e.file}
              </code>
              <span className={e.allowed && e.success ? "good" : "bad"}>
                {!e.allowed ? "越权" : !e.success ? "失败" : e.body_verified ? "正文已核验" : "成功"}
              </span>
              {e.content && (
                <details>
                  <summary>写入内容</summary>
                  <pre>{e.content}</pre>
                </details>
              )}
            </div>
          ))}
        </>
      )}
      {d.correction != null && (
        <details>
          <summary>回读与纠错证据</summary>
          <pre>{format(d.correction)}</pre>
        </details>
      )}
      {d.offline_file_check != null && (
        <details>
          <summary>事后文件检查</summary>
          <pre>{format(d.offline_file_check)}</pre>
        </details>
      )}
      {d.usage && (
        <p>
          {d.usage.calls} 次请求 · {d.usage.input + d.usage.output} Token · {d.usage.seconds}s ·{" "}
          {money(d.usage.micro_cny)}
        </p>
      )}
      <details>
        <summary>判分与回执指纹</summary>
        <pre>{format(trace(d))}</pre>
      </details>
    </article>
  );
}
export function Inspector({
  id,
  ids,
  close,
  source,
  supplement,
}: {
  id: string;
  ids: string[];
  close: () => void;
  source?: Pick<Trial, "trial_id" | "key">;
  supplement?: (trialId: string) => React.ReactNode;
}) {
  const [other, choose] = useState("");
  // Do not pair across partitions or repeat numbers, even when a case ID is reused.
  const peers = useQuery<Page>(
    source
      ? path(id) +
          "/trials" +
          query({
            business: source.key.business,
            case: source.key.case,
            repeat: source.key.repeat,
            limit: 100,
          })
      : null,
  );
  const list = peers.data?.items.filter(
    (row) => row.trial_id !== source?.trial_id && row.key.partition === source?.key.partition,
  );
  const shown = other ? [...ids, other] : ids;
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const node = ref.current!;
    node.showModal();
    return () => node.close();
  }, []);
  return (
    <dialog
      ref={ref}
      className={"ev ev-dialog " + (shown.length > 1 ? "paired" : "")}
      onCancel={close}
      aria-label="题次证据"
    >
      <div className="ev-line">
        <h3>{shown.length > 1 ? "同题同遍 · 交付对比" : "单题证据"}</h3>
        {list?.length ? (
          <select
            className="input"
            aria-label="同题对照"
            value={other}
            onChange={(e) => choose(e.target.value)}
          >
            <option value="">选择同题同遍的另一组</option>
            {list.map((t) => (
              <option key={t.trial_id} value={t.trial_id}>
                {arm(t.variant)} {t.variant !== t.key.candidate && " / " + arm(t.key.candidate)}
              </option>
            ))}
          </select>
        ) : peers.error ? (
          <button className="btn" onClick={peers.retry}>
            重新读取对照组
          </button>
        ) : null}
        <button className="btn" onClick={close}>
          关闭 ×
        </button>
      </div>
      <div className="ev-evidence">
        {shown.map((t) => (
          <Evidence key={t} id={id} trial={t}>{supplement?.(t)}</Evidence>
        ))}
      </div>
    </dialog>
  );
}

type Filters = Record<string, string>;
const fields = [
  "business",
  "variant",
  "skill_arm",
  "passed",
  "route",
  "delivery",
  "positive",
  "repeat",
  "case",
];
export function TrialTable({
  report,
  initial,
  scope,
  restore,
}: {
  report: Evaluation;
  initial: Filters;
  scope: Filters;
  restore: boolean;
}) {
  const [filters, set] = useState<Filters>(() => {
    const p = params();
    const saved = restore ? Object.fromEntries(fields.map((k) => [k, p.get("trial_" + k) || ""])) : {};
    return { ...saved, ...initial, ...scope };
  });
  const [offset, page] = useState(() => (restore ? Math.max(0, Number(params().get("offset")) || 0) : 0));
  useScope("report", report.run_id, {
    ...Object.fromEntries(fields.map((k) => ["trial_" + k, scope[k] ? "" : filters[k] || ""])),
    offset: offset || "",
  });

  const [selected, select] = useState<Trial>();
  const state = useQuery<Page>(path(report.run_id) + "/trials" + query({ ...filters, offset, limit: 10 }));
  const result = state.data;
  function control(k: string) {
    return {
      disabled: !!scope[k],
      value: filters[k] || "",
      onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
        set({ ...filters, [k]: e.target.value });
        page(0);
      },
    };
  }
  const file = report.source !== "imported" && report.source !== "automatic";
  return (
    <div className="card" id="trial-table">
      <div className="ev-line">
        <h3>逐题证据 {result && <small>· {result.total} 题次</small>}</h3>
        <button
          className="btn"
          onClick={() => {
            page(0);
            set(scope);
          }}
        >
          清除筛选
        </button>
      </div>
      <div className="ev-filters">
        <select className="input" aria-label="筛选业务" {...control("business")}>
          <option value="">全部业务</option>
          <Options items={report.businesses} />
        </select>
        <select className="input" aria-label="筛选组别" {...control("variant")}>
          <option value="">全部组别</option>
          <Options items={report.variants} groups />
        </select>
        {!!report.skill_arms.length && (
          <select className="input" aria-label="Skill 条件" {...control("skill_arm")}>
            <option value="">全部 Skill 条件</option>
            <Options items={report.skill_arms} groups />
          </select>
        )}
        <select className="input" aria-label="业务得分" {...control("passed")}>
          <option value="">全部结果</option>
          <option value="true">正确</option>
          <option value="false">错误</option>
        </select>
        {file && (
          <>
            <select className="input" aria-label="加载结果" {...control("route")}>
              <option value="">全部路由</option>
              <Options items={["loaded", "missed", "false_trigger", "not_triggered"]} />
            </select>
            <select className="input" aria-label="交付一致性" {...control("delivery")}>
              <option value="">全部交付</option>
              <Options
                items={["conflict", "partial_match", "full_match", "no_claim", "ambiguous", "invalid_file"]}
              />
            </select>
          </>
        )}
        {file && (
          <select className="input" aria-label="触发范围" {...control("positive")}>
            <option value="">全部范围</option>
            <option value="true">应触发</option>
            <option value="false">无需触发</option>
          </select>
        )}
        <input
          className="input"
          type="number"
          min={1}
          max={report.repeats}
          aria-label="重复号"
          placeholder="第几遍"
          {...control("repeat")}
        />
        <input className="input" aria-label="题号" placeholder="完整题号" {...control("case")} />
      </div>
      {!result ? (
        <Status {...state} />
      ) : (
        <>
          <div className="ev-scroll">
            <table>
              <thead>
                <tr>
                  {["题号 · 遍次", "组别", "结果", ...(file ? ["路由", "交付"] : []), "估算费用", "证据"].map(
                    (t) => (
                      <th key={t}>{t}</th>
                    ),
                  )}
                </tr>
              </thead>
              <tbody>
                {result.items.map((t: Trial) => (
                  <tr key={t.trial_id}>
                    <td>
                      {label(t.key.business)} · {t.key.case} · {t.key.repeat}
                    </td>
                    <td>
                      {arm(t.variant)} {t.variant !== t.key.candidate && " / " + t.key.candidate}
                    </td>
                    <td>
                      <Badge ok={t.passed} />
                    </td>
                    {file && <td>{t.route ? label(t.route.outcome) : "—"}</td>}
                    {file && <td>{t.delivery ? label(t.delivery.status) : "—"}</td>}
                    <td>{money(t.usage?.micro_cny)}</td>
                    <td>
                      <button className="ev-link" onClick={() => select(t)}>
                        查看
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {!result.total && <p className="muted">没有符合条件的题次，请调整筛选条件。</p>}
          <div className="ev-actions ev-space">
            <button className="btn" disabled={!offset} onClick={() => page(offset - 10)}>
              上一页
            </button>
            {result.total ? offset + 1 : 0} – {offset + result.items.length} / {result.total}
            <button
              className="btn"
              disabled={offset + result.items.length >= result.total}
              onClick={() => page(offset + 10)}
            >
              下一页
            </button>
          </div>
        </>
      )}
      {selected && (
        <Inspector
          id={report.run_id}
          ids={[selected.trial_id]}
          source={selected}
          close={() => select(undefined)}
        />
      )}
    </div>
  );
}
