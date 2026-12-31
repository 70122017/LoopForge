import { useEffect, useRef, useState, type FormEvent } from "react";
import { arm, money, query, request, RequestError, useQuery, type Evaluation } from "../hooks/evaluation";
import { readSheet } from "./ExcelUpload";
import {
  addPersonal, autoUrl, compatibleModels, IterationAuthorization, type Authorization, type Provider,
} from "./PersonalModels";
import { grading, type Grader } from "./TestCases";

const partitions = { validation: "验证题", locked_test: "独立验收题" };
const references: Record<Grader, unknown> = {
  exact: "答案",
  numeric: 3,
  rules: { contains: ["关键词"] },
  strict_json: { 数量: 3 },
  json: ["甲", "乙"],
};
type Partition = keyof typeof partitions;
type Draft = {
  variant: string;
  authorization_id?: string;
  goal: string;
  critical_fields: string[];
  validation: string;
  locked_test: string;
  max_target_calls: number;
  max_optimizer_calls: number;
  rounds?: number;
};
type Diagnosis = {
  status: "unmeasured" | "partial" | "measured";
  headroom_note: string;
  planned_cases: number;
  observed_cases: number;
  planned_families: number | null;
  observed_families: number | null;
  planned_trials: number;
  valid: number;
  passed: number | null;
  wrong: number | null;
  invalid: number;
  missing: number;
  repeated_cases: number;
  mixed_cases: number | null;
  repeated_errors: number | null;
};
type Baseline = {
  development: Diagnosis;
  validation: Diagnosis;
  actual_usage: Record<"calls" | "input" | "output" | "micro_cny", number | null> | null;
};
type Preview = {
  seal: string;
  engine: "gepa" | "skillopt";
  model: string;
  endpoint: string;
  variant: string;
  counts: { train: number; validation: number; locked_test: number };
  rounds: number;
  max_target_calls: number;
  minimum_training_calls: number;
  training_target_limit: number;
  acceptance_target_calls: number;
  max_optimizer_calls: number;
  disclosure: string;
  requires_token: boolean;
  max_tokens: number;
  max_optimizer_tokens: number;
  input_cny: number | null;
  output_cny: number | null;
  authorization: Authorization;
  baseline: Baseline;
};

export function IterationDiagnosis({ development: d, variant }: { development: Diagnosis; variant: string }) {
  const state = d.status === "unmeasured" ? "未测" : d.status === "partial" ? "部分已测"
    : d.wrong === 0 ? "实测全对" : "实测有错";
  return (
    <section className="iteration-diagnosis" aria-live="polite">
      <h4>原稿诊断 · {variant} · {state}</h4>
      <p>{d.headroom_note}</p>
      <div className="ev-facts">
        <span>独立题 {d.observed_cases} / {d.planned_cases}</span>
        <span>题族 {d.observed_families == null || d.planned_families == null
          ? "未知" : d.observed_families + " / " + d.planned_families}</span>
        <span>有效题次 {d.valid} / {d.planned_trials}</span>
        {d.passed != null && <b>答对 {d.passed} 题次</b>}
        {d.wrong != null && <b>答错 {d.wrong} 题次</b>}
      </div>
      <p>
        {d.repeated_cases
          ? <>复答 {d.repeated_cases} 题，其中复答波动 {d.mixed_cases} 题（有对有错），持续答错 {d.repeated_errors} 题。</>
          : "复答波动未测，暂无同题多次有效作答。"}
      </p>
      <small>缺失 {d.missing} 题次 · 异常 {d.invalid} 题次。缺失或核对不一致的答卷不计入对错。</small>
    </section>
  );
}

export function Confirmation({ plan, start }: { plan: Preview; start: (token: string) => void }) {
  const [token, setToken] = useState("");
  const [approved, approve] = useState(false);
  const usage = plan.baseline.actual_usage;
  const source = plan.authorization;
  return (
    <section className="auto-picker">
      <h3>核对迭代范围与费用</h3>
      <p>
        {arm(plan.variant)} · {plan.engine === "gepa" ? "GEPA" : "SkillOpt"} · 开发 {plan.counts.train} 题 ·
        验证 {plan.counts.validation} 题 · 独立验收 {plan.counts.locked_test} 题
        {plan.baseline.validation.status === "unmeasured" && "。验证题未测，独立验收仅在冻结后执行。"}
      </p>
      <strong>作答和改稿均使用 {plan.model}</strong>
      <p>
        {plan.requires_token ? "站点共享 API" : (source.scope === "temporary" ? "个人临时授权" : "个人已保存授权")}
        {" · "}{source.label}{!plan.requires_token && " · " + source.id.slice(-6)} · {plan.endpoint}
      </p>
      <p>{plan.disclosure}</p>
      <div className="iteration-budget">
        <h4>原评测实耗 · 仅 {plan.variant}，不占本次预算</h4>
        <p>
          {usage?.calls == null ? "请求次数未知" : usage.calls + " 次"} · 输入 {usage?.input ?? "未知"} Token ·
          输出 {usage?.output ?? "未知"} Token · 估算费用{usage?.micro_cny == null ? "未知" : " " + money(usage.micro_cny)}
        </p>
        <h4>本次请求预算 · 最多 {plan.rounds} {plan.engine === "gepa" ? "轮" : "步"}</h4>
        <div className="ev-facts">
          <span>训练作答最低预留 {plan.minimum_training_calls} 次</span>
          <span>训练作答上限 {plan.training_target_limit} 次</span>
          <span>独立验收预留 {plan.acceptance_target_calls} 次</span>
        </div>
        <div className="ev-facts">
          <b>作答上限 {plan.max_target_calls} 次（含验收）</b>
          <b>分析与改稿上限 {plan.max_optimizer_calls} 次</b>
        </div>
        <p>
          两项上限都含重试。最低预留按{plan.engine === "gepa" ? "首轮" : "固定周期"}作答计算，
          不含改稿请求，无法保证完成全部训练。
        </p>
        <h4>Token 和费用</h4>
        <p>每次最多输出 {plan.max_tokens} Token（作答）或 {plan.max_optimizer_tokens} Token（改稿）。</p>
        <p>
          {plan.input_cny == null || plan.output_cny == null
            ? "未提供单价，估算费用未知。"
            : "每百万 Token 输入 ¥" + plan.input_cny + "，输出 ¥" + plan.output_cny + "。实际用量未定，总费用未知。"}
          本次按请求次数设限，未设金额上限。实际费用以服务商账单为准。
        </p>
      </div>
      {plan.requires_token && (
        <label>
          团队接口执行口令
          <input
            className="input"
            type="password"
            autoComplete="off"
            value={token}
            onChange={(e) => setToken(e.target.value)}
          />
        </label>
      )}
      <label>
        <input type="checkbox" checked={approved} onChange={(e) => approve(e.target.checked)} />
        我同意向上述模型服务发送本次迭代所需的数据，确认调用上限和费用。
      </label>
      <button
        type="button"
        className="btn primary"
        disabled={!approved || (plan.requires_token && !token)}
        onClick={() => start(token)}
      >
        确认并启动自动迭代
      </button>
    </section>
  );
}

export default function EvaluationIteration({ report, writable }: { report: Evaluation; writable: boolean }) {
  const [cases, setCases] = useState({ validation: "", locked_test: "" });
  const [review, setReview] = useState<{ draft: Draft; plan: Preview }>();
  const [busy, wait] = useState(false);
  const [error, fail] = useState("");
  const active = useRef<AbortController>();
  const revision = useRef(0);
  useEffect(() => () => active.current?.abort(), []);

  const variants = report.variants.filter((id) => id === "V1" || id === "V2");
  const [variant, select] = useState(variants.length === 1 ? variants[0] : "");
  const [open, expand] = useState(false);
  const [authorization, selectAuthorization] = useState<string>();
  const prompt = report.target === "prompt";
  const grader = report.grader as Grader;
  const excel = grader === "strict_json";
  const fields = excel || grader === "json";
  const base = "/api/runs/" + encodeURIComponent(report.run_id) + "/iteration/";
  const baseline = useQuery<Baseline & { authorization: Authorization }>(
    open && variant ? base + "baseline?variant=" + variant : null,
  );
  const source = baseline.data?.authorization;
  const canTrain = writable && report.cases <= 94;
  const personal = source && source.scope !== "site";
  const catalog = useQuery<Provider[]>(
    canTrain && personal ? autoUrl + "providers" + query({ source_run_id: report.run_id }) : null,
  );
  const choices = source ? compatibleModels(source, catalog.data || []) : [];
  const selected = choices.find((m) => m.id === (authorization ?? source?.id));
  if (!variants.length || !report.target || !Object.prototype.hasOwnProperty.call(grading, grader)) return null;

  function invalidate() {
    revision.current++;
    fail("");
    setReview(undefined);
  }
  async function run(action: (signal: AbortSignal) => Promise<void>) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    wait(true);
    fail("");
    try {
      await action(controller.signal);
    } catch (e) {
      setReview(undefined);
      if (personal && e instanceof RequestError && e.status === 409) catalog.retry();
      fail((e as Error).message);
    } finally {
      active.current = undefined;
      wait(false);
    }
  }
  function choose(id: string) {
    invalidate();
    selectAuthorization(id);
  }
  function authorize(data: FormData) {
    if (!source || !personal) return;
    void run(async () => {
      const [grant] = await addPersonal(data, { source, runId: report.run_id });
      choose(grant.id);
      catalog.retry();
    });
  }
  function load(key: Partition, file: File) {
    invalidate();
    void run(async () => {
      if (file.size > 2097152) throw Error("文件超过 2 MiB。");
      const text =
        excel && /\.xlsx$/i.test(file.name)
          ? (await readSheet(file, "automatic")).dataset
          : new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      setCases({ ...cases, [key]: text });
    });
  }
  function preview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (review) return;
    if (!source || (personal && !selected)) {
      fail(!source ? "请先选择起始版本并核对原稿诊断。" : "请选择同配置的个人模型或新建临时授权。");
      return;
    }
    const form = new FormData(event.currentTarget);
    const draft: Draft = {
      ...cases,
      variant,
      ...(selected && { authorization_id: selected.id }),
      goal: String(form.get("goal")).trim(),
      critical_fields: String(form.get("critical_fields") || "")
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
      max_target_calls: Number(form.get("max_target_calls")),
      max_optimizer_calls: Number(form.get("max_optimizer_calls")),
      ...(prompt ? { rounds: Number(form.get("rounds")) } : {}),
    };
    void run(async (signal) => {
      if (!draft.goal) throw Error("请填写迭代目标。");
      if (![draft.max_target_calls, draft.max_optimizer_calls, draft.rounds ?? 1].every(Number.isSafeInteger))
        throw Error("请使用有效的整数填写轮数和调用上限。");
      const version = revision.current;
      const plan = await request<Preview>(base + "preview", draft, signal);
      // The user can close the panel while preview is pending, even when the fieldset is disabled.
      if (signal.aborted || version !== revision.current) return;
      if (
        !plan.seal ||
        plan.variant !== draft.variant ||
        plan.model !== report.model ||
        plan.endpoint !== source.endpoint ||
        plan.authorization?.id !== (selected ?? source).id ||
        plan.authorization.scope !== (selected ?? source).scope ||
        plan.requires_token !== !personal ||
        plan.engine !== (prompt ? "gepa" : "skillopt") ||
        plan.counts.train !== report.cases ||
        (prompt && plan.rounds !== draft.rounds) ||
        plan.max_target_calls !== draft.max_target_calls ||
        plan.max_optimizer_calls !== draft.max_optimizer_calls
      )
        throw Error("预览与本次评测或设置不一致，请刷新报告后重试。");
      setReview({ draft, plan });
    });
  }
  function start(token: string) {
    if (!review) return;
    void run(async (signal) => {
      const result = await request<{ run_id: number }>(
        base + "start",
        { ...review.draft, seal: review.plan.seal, approved: true, access_token: token },
        signal,
      );
      if (!signal.aborted) window.location.hash = "monitor/" + result.run_id;
    });
  }

  const origin = (
    <>
      <label>
        起始版本
        <select className="input" name="variant" value={variant} onChange={(e) => {
          invalidate();
          select(e.target.value);
          if (authorization === "new") selectAuthorization("");
        }}>
          {variants.length > 1 && <option value="">选择一份稿件</option>}
          {variants.map((id) => <option key={id} value={id}>{arm(id)}</option>)}
        </select>
      </label>
      {baseline.error ? (
        <div role="alert" className="form-error">
          {baseline.error.message} <button type="button" className="btn" onClick={baseline.retry}>重试</button>
        </div>
      ) : baseline.data ? (
        <IterationDiagnosis variant={variant} development={baseline.data.development} />
      ) : <p className="muted">{variant ? "核对历史答卷中…" : "选稿即可查看原稿诊断，无需补题或提供密钥。"}</p>}
    </>
  );
  if (!canTrain) return (
    <>
      <p className="muted">{!writable ? "继续自动迭代需要此项目的编辑权限。"
        : "本次评测超过 94 道开发题，无法在 96 题上限内另加验证题和独立验收题。"}</p>
      <details className="card iteration-readonly" onToggle={(e) => expand(e.currentTarget.open)}>
        <summary>查看原稿诊断</summary>
        {origin}
      </details>
    </>
  );
  return (
    <details className="card iteration" onToggle={(e) => {
      expand(e.currentTarget.open);
      if (!e.currentTarget.open) {
        invalidate();
        if (authorization === "new") selectAuthorization("");
        baseline.retry();
        catalog.retry();
      }
    }}>
      <summary>继续自动迭代 · {prompt ? "Prompt / GEPA" : "Skill 正文 / SkillOpt"}</summary>
      <p>
        评测 #{report.run_id} 的全部 {report.cases} 道题用作开发题，页面筛选不改变范围。
        沿用 {report.model} 和「{grading[grader]}{grader === "numeric" ? " ± " + report.abs_tol : ""}」评分。
        {!prompt && "只改正文，Agent 加载与交付需另测。"}
      </p>
      <fieldset disabled={busy} className="task-form br-form">
        {origin}
        {personal && (
          <IterationAuthorization
            source={source}
            choices={choices}
            selected={authorization === "new" ? "new" : selected?.id || ""}
            choose={choose}
            authorize={authorize}
          />
        )}
        {catalog.error && (
          <div role="alert" className="form-error">
            {catalog.error.message} <button className="btn" type="button" onClick={catalog.retry}>重新读取个人模型</button>
          </div>
        )}
        <form onSubmit={preview} onChange={invalidate} autoComplete="off">
          <div className="job-basics">
            <label>
              迭代目标
              <input className="input" name="goal" required placeholder="说明希望改善的业务结果" />
            </label>
            {fields && (
              <label>
                关键字段（可选）
                <input className="input" name="critical_fields" placeholder="共有的顶层字段名，用逗号分隔" />
              </label>
            )}
          </div>
          <h4>补充两组未用过的新题</h4>
          <p className="muted">
            验证题用于选稿，独立验收题只在冻结后使用。三组共 6 至 96 题，题号、题族和输入不能跨组重复。
            工作台手填题从 q1 编号，题族为 manual。
            每行一个 JSON 对象，填写 id、family、prompt、expected，可另填 input 和 should_trigger。
            {excel && <a href="/api/evaluations/excel/automatic" download>下载字段核对模板</a>}
          </p>
          <div className="grid two">
            {(Object.keys(partitions) as Partition[]).map((key) => (
              <div key={key}>
                <div className="skill-caption">
                  <label htmlFor={"iteration-" + key}>{partitions[key]} · JSONL</label>
                  <label className="skill-upload">
                    导入{excel ? " JSONL / Excel" : "文件"}
                    <input
                      type="file"
                      accept={excel ? ".jsonl,.xlsx" : ".jsonl"}
                      aria-label={"导入" + partitions[key]}
                      onChange={(e) => {
                        const file = e.currentTarget.files?.[0];
                        e.currentTarget.value = "";
                        if (file) load(key, file);
                      }}
                    />
                  </label>
                </div>
                <textarea
                  id={"iteration-" + key}
                  className="textarea ev-editor"
                  required
                  spellCheck={false}
                  placeholder={JSON.stringify({
                    id: key === "validation" ? "v1" : "t1",
                    family: partitions[key] + "族",
                    prompt: partitions[key] + "面",
                    expected: references[grader],
                  })}
                  value={cases[key]}
                  onChange={(e) => setCases({ ...cases, [key]: e.target.value })}
                />
              </div>
            ))}
          </div>
          <div className="job-basics">
            {prompt && (
              <label>
                GEPA 最大轮数
                <input className="input" type="number" name="rounds" min="1" required defaultValue="4" />
              </label>
            )}
            <label>
              作答次数上限（含验收和重试）
              <input className="input" type="number" name="max_target_calls" min="1" required />
            </label>
            <label>
              分析与改稿次数上限（含重试）
              <input className="input" type="number" name="max_optimizer_calls" min="1" required />
            </label>
          </div>
          {!review && (
            <div className="preview-action">
              <small>预览只检查配置，不调用模型。离开页面将清空表单。</small>
              <button type="submit" disabled={!source || (personal && !selected)} className="btn primary">预览自动迭代</button>
            </div>
          )}
        </form>
        {review && <Confirmation plan={review.plan} start={start} />}
        {busy && <span role="status">处理中…</span>}
        {error && <div className="form-error" role="alert">{error}</div>}
      </fieldset>
    </details>
  );
}
