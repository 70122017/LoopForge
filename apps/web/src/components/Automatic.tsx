import AmountLimit from "./AmountLimit";
import { grading, type Grader } from "./TestCases";
import { useEffect, useState } from "react";
import { useQuery, path, label, money } from "../hooks/evaluation";

import { PersonalModels, type Provider, autoUrl, scopeName } from "./PersonalModels";

type Limit = { requests: number; micro_cny: number; max_micro_cny?: number };
export { autoUrl };
export type Batch = {
  plan_ids: string[];
  variants: string[];
  grader: Grader;
  target: "prompt" | "skill";
  seals: string[];
  project_id: number;
  cases: number;
  repeats: number;
  routes: (Provider & { limits: Limit })[];
  budget: Limit;
  disclosure: string;
  iteration_warning?: string;
};

export function ModelPicker({
  amount, setAmount,
  apis,
  setApis,
  repeats,
  repeat,
  cases,
  arms,
}: {
  amount: string; setAmount: (s: string) => void;
  apis: string[];
  setApis: (x: string[]) => void;
  repeats: string;
  repeat: (v: string) => void;
  cases: number;
  arms: number;
}) {
  const list = useQuery<Provider[]>(autoUrl + "providers");
  return (
    <section className="auto-picker">
      <div className="ev-line">
        <h3>
          <span>3</span>选择模型
        </h3>
        <label>
          每题每版作答次数{" "}
          <input
            className="input"
            type="number"
            min={1}
            step={1}
            value={repeats}
            onChange={(e) => repeat(e.target.value)}
          />
        </label>
      </div>
      {list.error ? (
        <button className="btn" onClick={list.retry}>
          {list.error.message} · 重试
        </button>
      ) : null}
      {!list.data && !list.error && <p>读取模型中…</p>}
      <PersonalModels models={list.data || []} apis={apis} changed={setApis} reload={list.retry} />
      <AmountLimit value={amount} change={setAmount} />
      {cases > 0 && (
        <p>
          已选 {apis.length} 个 API · 共 {cases * arms * Number(repeats) * apis.length}{" "}
          次作答。预览不发送题目。
        </p>
      )}
    </section>
  );
}

export function BatchConfirmation({ batch, start }: { batch: Batch; start: (token: string) => void }) {
  const [token, enter] = useState("");
  const [ok, approve] = useState(false);
  const team = batch.routes.some((m) => !m.scope);
  const unknown = batch.routes.some((m) => m.input_cny == null);
  const ready = batch.routes.every((m) => m.ready);
  return (
    <section className="auto-picker" onChange={(e) => e.stopPropagation()}>
      <h3>核对发送范围与费用</h3>
      <p>
        {batch.target === "prompt" ? "Prompt" : "Skill"} · {batch.variants.map(label).join(" / ")} ·{" "}
        {grading[batch.grader]}
      </p>
      <p>{batch.disclosure}</p>
      {batch.iteration_warning && (
        <p role="alert" className="form-error">{batch.iteration_warning}</p>
      )}
      <div className="br-scroll">
        <table className="fee-preview">
          <thead>
            <tr>
              <th>服务与模型</th>
              <th>请求数</th>
              <th>单次最大输出</th>
              <th>预留预算</th>
            </tr>
          </thead>
          <tbody>
            {batch.routes.map((m) => (
              <tr key={m.id}>
                <td>
                  {scopeName(m)} · {m.label} · {m.model}
                  <br />
                  <small>{m.endpoint}</small>
                </td>
                <td data-title="请求数">{m.limits.requests}</td>
                <td data-title="单次最大输出">{m.max_tokens} Token</td>
                <td data-title="预留预算">{m.input_cny == null ? "费用未知" : money(m.limits.micro_cny)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p>
        <strong>
          {batch.cases} 题 × {batch.variants.length} 组 × {batch.repeats} 遍 × {batch.routes.length} 个模型 ·
          总计 {batch.budget.requests} 次 ·{" "}
          {unknown ? "整批费用未知" : "预留 " + money(batch.budget.micro_cny)}
        </strong>
      </p>
      {batch.budget.max_micro_cny != null && (
        <p><strong>本批金额上限 {money(batch.budget.max_micro_cny)}</strong> · 所有模型共用，按配置单价核算。</p>
      )}
      {unknown && <p role="status">未填单价的模型仍可能收费，只限制请求数和单次输出，不设金额上限。</p>}
      <p>
        已填单价时按输入字节和最大输出预留，按服务返回的用量及配置单价估算。实际计费以服务商为准。失败不自动重试。
      </p>
      {ready ? (
        <>
          {team && (
            <label>
              团队接口执行口令
              <input
                className="input"
                type="password"
                autoComplete="off"
                value={token}
                onChange={(e) => enter(e.target.value)}
              />
            </label>
          )}
          <label>
            <input type="checkbox" checked={ok} onChange={(e) => approve(e.target.checked)} />{" "}
            我确认将本批题面、输入和选定的指令发送到上表所列服务，并同意本次调用范围及费用。
          </label>
        </>
      ) : (
        <p role="status">
          仅预览，尚未发出请求。以下 API 未配置密钥或执行口令，请取消勾选或联系维护者启用。
          {batch.routes
            .filter((m) => !m.ready)
            .map((m) => m.label)
            .join("、")}
        </p>
      )}
      <button
        className="btn primary"
        disabled={!ready || !ok || (team && !token)}
        onClick={() => start(token)}
      >
        确认并开始付费评测
      </button>
    </section>
  );
}

type Peer = {
  id: number;
  label: string;
  api: string;
  model: string;
  state: string;
  planned: number;
  max_micro_cny?: number | null;
  usage: { requests: number; pending: number; micro_cny: number | null };
  variants: string[];
  passed?: number[];
  fixed?: number;
  harmed?: number;
};
export function ModelResults({ id }: { id: string | number }) {
  const [tick, refresh] = useState(0);
  const peers = useQuery<Peer[]>(path(id) + "/models", tick);
  const live = peers.data?.some((p) => p.state === "running" || p.state === "queued");
  useEffect(() => {
    if (!live) return;
    const i = window.setInterval(() => refresh((v) => v + 1), 4000);
    return () => window.clearInterval(i);
  }, [live, id]);
  if (peers.error)
    return (
      <button className="btn" onClick={peers.retry}>
        重新加载本批结果
      </button>
    );
  if (!peers.data?.length) return null;
  const ids = peers.data[0].variants;
  const from = ids[ids.length - 2],
    to = ids[ids.length - 1];
  const pair = from ? label(from) + " → " + label(to) : "";

  return (
    <section className="card ev auto-results">
      <h3>本批模型对比{pair ? " · " + pair : ""}</h3>
      <p>
        {peers.data[0].max_micro_cny != null && <>本批金额上限 {money(peers.data[0].max_micro_cny)}。</>}
        各模型独立评分。费用含未结算的预留，
        {peers.data.some((p) => p.usage.micro_cny == null)
          ? "部分模型未填单价，整批费用未知"
          : "整批共 " + money(peers.data.reduce((a, p) => a + (p.usage.micro_cny ?? 0), 0))}
        。
      </p>
      <div className="br-scroll">
        <table>
          <thead>
            <tr>
              <th>API 与模型</th>
              <th>状态</th>
              {ids.map((k) => (
                <th key={k}>{label(k)}通过</th>
              ))}
              {pair && <th>修复 / 误伤</th>}
              <th>请求 / 计划</th>
              <th>费用估算</th>
              <th>查看</th>
            </tr>
          </thead>
          <tbody>
            {peers.data.map((p) => (
              <tr key={p.id}>
                <td>
                  {String(p.id) === String(id) ? "当前 · " : ""}
                  {p.label} · {p.model}
                  <br />
                  <small>
                    #{p.id} · {p.api}
                  </small>
                </td>
                <td>{p.state === "invalid" ? "校验失败" : label(p.state)}</td>
                {ids.map((_, k) => (
                  <td key={k}>{p.passed ? p.passed[k] + " / " + p.planned / ids.length : "—"}</td>
                ))}
                {pair && <td>{p.passed ? p.fixed + " / " + p.harmed : "—"}</td>}
                <td>
                  {p.usage.requests} / {p.planned}
                </td>
                <td>{p.usage.micro_cny == null ? "未知" : money(p.usage.micro_cny)}</td>
                <td>
                  <a href={"#monitor/" + p.id}>进度</a>
                  {p.passed && (
                    <>
                      　<a href={"#report/" + p.id}>报告</a>
                    </>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
