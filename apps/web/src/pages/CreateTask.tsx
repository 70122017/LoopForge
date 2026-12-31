import EvaluationForm from "../components/EvaluationForm";
import { useEffect, useState } from "react";
import { api, GraderKind, OptimizationTestCase, RunInfo, RunMode, useApi } from "../hooks/useApi";
import { rememberRun } from "../components/RunPicker";
import ReflectionDemo from "../components/ReflectionDemo";
import { gepaTargets, singleOptimizer, type OptimizerChoice } from "../hooks/optimizer";

const MODES = [
  { id: "evaluate", name: "仅评测", help: "测一个版本，定位失败题", submit: "开始评测" },
  { id: "compare", name: "版本对比", help: "固定两版，检查修复和退化", submit: "开始对比" },
  { id: "optimize", name: "自动迭代", help: "分析错误，生成并筛选候选", submit: "创建并启动优化" },
] as const;

const GRADERS: Record<GraderKind, [string, string, string]> = {
  exact: ["文本精确匹配", "逐字比较文本，区分大小写、换行和首尾空格。", "退款"],
  json: ["JSON 结构匹配", "忽略排版和对象键顺序。数组顺序、字段和值类型必须一致。", '{"intent":"退款","amount":80}'],
  numeric: ["数值容差", "只接受纯数值。绝对容差和参考值绝对值乘相对容差，取较大者。", "12.50"],
  rules: ["规则校验", "每题填写一个规则对象。支持必含词、禁用词、顶层必需键和最大字符数，所有条件均须满足。", '{"contains":["已成交"],"excludes":["预计"],"max_length":50}'],
  judge: ["模型评分", "评审模型逐题打分，分数达到 0.5 计为通过。每条回答额外调用一次模型。", "写明结论并列出依据"],
  tool: ["工具轨迹核对", "按顺序核对记录里的工具名称和参数。仅检查轨迹，不执行工具。", '[{"tool":"search","params":{"id":7}}]'],
};

const blank = (): OptimizationTestCase => ({question: "", expected_answer: ""});
type Source = "replay" | "llm_classifier" | "mock" | "mock_skill";
type Artifact = "prompt" | "skill";
const END = new Set(["failed", "completed", "paused"]);

function TextFile({ label, onLoad, onError }: {
  label: string; onLoad: (text: string) => void; onError: (msg: string) => void;
}) {
  return <label className="file-link">{label}<input type="file" className="review-upload" accept=".txt,.md,.json" onChange={async e => {
    const file = e.currentTarget.files?.[0];
    e.currentTarget.value = "";
    if (!file) return;
    try {
      if (file.size > 2 * 1024 * 1024) throw new Error("文件不能超过 2 MiB");
      onLoad(await file.text()); onError("");
    } catch (err) { onError(err instanceof Error ? err.message : "文件读取失败"); }
  }}/></label>;
}

export default function CreateTask({pack}:{pack:boolean}) {
  const { loading, error, call } = useApi();
  const [mode, setMode] = useState<RunMode>("evaluate");
  const [source, setSource] = useState<Source>("replay");
  const [kind, setKind] = useState<GraderKind>("json");
  const [absTol, setAbsTol] = useState("0.00001");
  const [relTol, setRelTol] = useState("0.001");
  const [projectName, setProjectName] = useState("");
  const [name, setName] = useState("");
  const [artifact, setArtifact] = useState<Artifact>("prompt");
  const [original, setOriginal] = useState("");
  const [second, setSecond] = useState("");
  const [goal, setGoal] = useState("");
  const [protectedText, setProtectedText] = useState("");
  const [cases, setCases] = useState<OptimizationTestCase[]>([blank()]);
  const [skillStepLimit, setSkillStepLimit] = useState("");
  const [maxRounds, setMaxRounds] = useState("2");
  const [targetLimit, setTargetLimit] = useState("180");
  const [editorLimit, setEditorLimit] = useState("10");
  const [choice, setChoice] = useState<OptimizerChoice>("auto");
  const [maxCandidates, setMaxCandidates] = useState("2");
  const [maxTokens, setMaxTokens] = useState("");
  const [provider, setProvider] = useState("openai");
  const [model, setModel] = useState("deepseek-flash");
  const [apiBase, setApiBase] = useState("https://api.deepseek.com");
  const [apiKey, setApiKey] = useState("");
  const [warning, setWarning] = useState("");
  const [created, setCreated] = useState<{id: number; name: string; count: number}>();
  const [status, setStatus] = useState<RunInfo>();
  const [unavailable, setUnavailable] = useState(false);
  const runId = created?.id;
  const replay = source === "replay";
  const compare = mode === "compare";
  const optimize = mode === "optimize";
  const canUseSkillOpt = optimize && source === "llm_classifier"
    && kind !== "judge" && kind !== "tool";
  const canUseGepa = canUseSkillOpt && artifact === "prompt";
  const mock = source === "mock" || source === "mock_skill";
  const usesModel = !replay && (!mock || optimize || kind === "judge");
  const modeInfo = MODES.find(m => m.id === mode)!;
  const hasWork = !!(projectName || name || original || second || goal || cases.some(c => Object.values(c).some(Boolean)));
  const count = cases.filter(c => c.question.trim()).length;
  const automatic = canUseGepa && count >= 6 ? "pareto" : "legacy";
  const optimizer = !optimize || choice === "auto" ? automatic : choice;
  const skillopt = optimizer === "skillopt";
  const official = optimizer !== "legacy";
  const explicit = cases.some(c => c.partition != null);
  const locked = cases.filter(c => c.partition === "locked_test").length;
  const training = cases.filter(c => c.partition === "train").length;
  const limits = explicit && !skillopt && optimize
    ? {max_target_calls: Number(targetLimit), max_optimizer_calls: Number(editorLimit)} : undefined;
  const estimate = limits && official
    ? gepaTargets(training, count - training - locked, locked, Number(maxRounds)) : undefined;
  const pending = loading || !!(created && !unavailable && !END.has(status?.phase || ""));

  useEffect(() => {
    if (!runId) return;
    let active = true;
    let timer: number;
    const poll = async () => {
      try {
        const latest = await api.getRun(runId);
        if (!active) return;
        setStatus(latest); setUnavailable(false);
        if (END.has(latest.phase)) return;
      } catch { if (!active) return; setUnavailable(true); }
      timer = window.setTimeout(poll, 1800);
    };
    void poll();
    return () => {active = false; window.clearTimeout(timer);};
  }, [runId]);

  function configure(nextMode: RunMode, nextSource: Source, nextArtifact: Artifact) {
    if (nextMode === "optimize" && nextSource === "replay") nextSource = "llm_classifier";
    if (nextSource.startsWith("mock")) nextSource = nextArtifact === "skill" ? "mock_skill" : "mock";
    if ((kind === "judge" && nextSource === "replay")
      || (kind === "tool" && (nextArtifact !== "skill" || nextSource === "llm_classifier"))) setKind("json");
    setMode(nextMode); setSource(nextSource); setArtifact(nextArtifact); setWarning("");
  }

  function sample() {
    setMode("compare"); setSource("replay"); setKind("json"); setArtifact("prompt");
    setName("退款意图 · 两版对比"); setProjectName("本地示例"); setWarning("");
    setOriginal("提取意图和金额，输出 JSON。");
    setSecond("提取意图和金额。金额用数字，没有给出金额时填 null，输出 JSON。");
    setCases([
      {question:"退款 80 元", expected_answer:'{"intent":"退款","amount":80}', baseline_answer:'{"amount":80,"intent":"退款"}', candidate_answer:'{"intent":"退款","amount":80}'},
      {question:"帮我申请退款", expected_answer:'{"intent":"退款","amount":null}', baseline_answer:'{"intent":"退款","amount":0}', candidate_answer:'{"intent":"退款","amount":null}'},
      {question:"查询订单", expected_answer:'{"intent":"查询","amount":null}', baseline_answer:'{"intent":"查询","amount":null}', candidate_answer:'{"intent":"退款","amount":null}'},
    ]);
  }

  function importCases(text: string) {
    const data = JSON.parse(text);
    if (!Array.isArray(data) || !data.length) throw new Error("请导入非空的 JSON 用例数组。");
    const partitioned = data.some(row => row?.partition != null || row?.family_id != null);
    if (data.length > (partitioned ? 96 : 50)) throw new Error("普通题单最多 50 题，明确分区题单最多 96 题。");
    const families = new Map<string, string>();
    if (partitioned && new Set(data.map(row => row?.partition)).size !== 3)
      throw new Error("分区题单必须完整包含 train、validation 和 locked_test。");
    const next = data.map((row, i) => {
      if (!row || typeof row.question !== "string" || typeof row.expected_answer !== "string"
        || ["baseline_answer", "candidate_answer"].some(key => row[key] != null && typeof row[key] !== "string")) {
        throw new Error("第 " + (i + 1) + " 题需要字符串类型的题目、参考答案和可选的回放输出。");
      }
      if (partitioned) {
        const id = typeof row.family_id === "string" && row.family_id.trim().toLowerCase();
        if (!id || !["train", "validation", "locked_test"].includes(row.partition))
          throw new Error(`第 ${i + 1} 题缺少有效的 partition 或 family_id。`);
        if (families.has(id) && families.get(id) !== row.partition) throw new Error("同一题族不能跨分区。");
        families.set(id, row.partition);
      }
      return {question: row.question, expected_answer: row.expected_answer, partition: row.partition, family_id: row.family_id,
        baseline_answer: row.baseline_answer, candidate_answer: row.candidate_answer};
    });
    setCases(next);
  }

  function field(row: OptimizationTestCase, index: number, key: keyof OptimizationTestCase, label: string, hint: string) {
    return <label>{label}<textarea className="textarea" rows={2} value={row[key] ?? ""} placeholder={hint}
      onChange={e => setCases(cases.map((c, i) => i === index ? {...c, [key]: e.target.value} : c))} /></label>;
  }

  async function start() {
    if (pending) return;
    if (!projectName.trim() || !name.trim() || !original.trim()) return setWarning("请填写项目、任务和原版内容。");
    if (compare && (!second.trim() || second.trim() === original.trim())) return setWarning("请提供与原版不同的第二版内容。");
    if (optimize && !goal.trim()) return setWarning("请填写优化目标。");
    if (skillopt && (!canUseSkillOpt || count < 6))
      return setWarning("SkillOpt 需要模型作答、本地评分和至少 6 道独立题。");
    const protectedLines = protectedText.split(/\r?\n/).filter(line => line.trim());
    if (skillopt && protectedLines.some(line => !original.includes(line)))
      return setWarning("保护片段必须逐字出现在原稿中，请检查文本和空格。");
    if (explicit && !optimize)
      return setWarning("已分区的题单用于自动迭代。固定评测请导入不含分区的题单。");
    if (explicit && !skillopt && artifact === "skill")
      return setWarning("这份 Skill 已划分开发、验证和验收题。请手选 SkillOpt，使用模型作答和本地评分。");
    if (explicit && !skillopt && (!canUseGepa || count < 6))
      return setWarning("分区题单需要模型作答、本地评分和至少 6 道独立题。");
    if (official && !skillopt && (!canUseGepa || count < 6))
      return setWarning("官方 GEPA 需要至少 6 道独立题、Prompt、模型直答和本地评分。也可切回 LoopRunner。");
    if (limits && Object.values(limits).some(value => !Number.isSafeInteger(value) || value < 1))
      return setWarning("作答和改稿请求上限都需要填写正整数。");
    if (limits && limits.max_target_calls < (estimate?.minimum ?? count + locked))
      return setWarning("作答上限不足以完成首轮训练和两版验收，请调整上限或题单。");
    if (kind === "numeric" && (!absTol || !relTol || Number(absTol) < 0 || Number(relTol) < 0 || Number(relTol) >= 1))
      return setWarning("绝对容差不能小于 0，相对容差需在 0 到 1 之间且不含 1。");
    if (usesModel && (!provider.trim() || !model.trim() || !apiBase.trim())) return setWarning("请补充模型配置。");
    const validCases: OptimizationTestCase[] = [];
    for (const [i, row] of cases.entries()) {
      if (!row.question.trim() || !row.expected_answer.trim()) return setWarning("请补全第 " + (i + 1) + " 题的题目和参考答案，或移除空行。");
      if (replay && (row.baseline_answer == null || (compare && row.candidate_answer == null)))
        return setWarning("请填写第 " + (i + 1) + " 题的已有输出。");
      validCases.push({question: row.question, expected_answer: row.expected_answer,
        partition: row.partition, family_id: row.family_id,
        baseline_answer: replay ? row.baseline_answer : undefined, candidate_answer: compare && replay ? row.candidate_answer : undefined});
    }
    setWarning(""); setCreated(undefined); setStatus(undefined); setUnavailable(false);
    const llm = usesModel ? { provider: provider.trim(), model_name: model.trim(), api_base: apiBase.trim(), api_key: apiKey } : undefined;
    const result = await call(() => api.runOptimization({
      project_name: projectName.trim(), task_name: name.trim(), artifact_type: artifact,
      run_mode: mode, prompt_content: original, candidate_content: compare ? second : undefined,
      optimization_goal: optimize ? goal.trim() : "", test_cases: validCases,
      grader: kind === "numeric" ? {kind, abs_tol: Number(absTol), rel_tol: Number(relTol)} : {kind},
      optimizer: optimize ? singleOptimizer(optimizer, limits, protectedLines) : undefined,
      max_seconds: explicit ? 7200 : undefined,
      max_rounds: skillopt ? (skillStepLimit ? Number(skillStepLimit) : undefined) : optimize ? Number(maxRounds) : 1, max_candidates_per_round: optimize && !official && !explicit ? Number(maxCandidates) : 1,
      max_tokens: usesModel && maxTokens ? Number(maxTokens) : explicit ? 2000000 : undefined,
      adapter_type: source, llm, test_llm: llm,
    }));
    if (result) {
      setCreated({id: result.run_id, name, count: result.test_case_count});
      rememberRun(result.run_id);
    }
  }

  const phase = status?.phase;
  const fileProps = {onError: setWarning};
  return <section className="view active">
    <nav className="report-tabs" aria-label="创建方式">
      <a href="#create" aria-current={!pack?"page":undefined}>单稿、版本对比与迭代</a>
      <a href="#create/pack" aria-current={pack?"page":undefined}>评测任务包 · Agent 与 Skill</a>
    </nav>
    {pack ? <EvaluationForm/> : <div className="card form-card task-form">
      <div className="head"><h3>运行模式</h3>{!hasWork && <button className="btn sample-button" onClick={sample}>填入本地对比示例</button>}</div>
      <div className="mode-options">{MODES.map(m => <button key={m.id} aria-pressed={mode === m.id}
        onClick={() => configure(m.id, source, artifact)}><b>{m.name}</b><small>{m.help}</small></button>)}</div>
      <div className="grid two">
        <label>项目名称<input className="input" value={projectName} onChange={e => setProjectName(e.target.value)} placeholder="例如 客服分类系统" /></label>
        <label>任务名称<input className="input" value={name} onChange={e => setName(e.target.value)} placeholder="例如 退款意图识别" /></label>
        <label>评测对象<select className="input" value={artifact} onChange={e => configure(mode, source, e.target.value as Artifact)}>
          <option value="prompt">Prompt</option><option value="skill">Skill</option>
        </select></label>
        <label>执行方式<select className="input" value={source} onChange={e => configure(mode, e.target.value as Source, artifact)}>
          {!optimize && <option value="replay">本地回放已有输出</option>}
          <option value="llm_classifier">模型作答 · {artifact === "skill" ? "加载 Skill 指令" : "使用 Prompt"}</option>
          <option value={artifact === "skill" ? "mock_skill" : "mock"}>{artifact === "skill" ? "模拟债券工具" : "模拟客服分类"}（仅演示）</option>
        </select></label>
      </div>
      <p className="task-hint">{replay ? "直接对已收集的答案评分，不调用模型。提交后题目和输出保存在本项目数据库。" :
        mock ? "模拟执行器不读取版本内容，结果仅验证流程，不能衡量真实提升。" :
        artifact === "skill" && skillopt ? "SkillOpt 只改正文。标准 SKILL.md 的文件头单独保留，作答和验收只用正文，不执行工具。" :
        artifact === "skill" ? "把上传内容作为系统指令传入模型，仅测指令效果，不加载脚本或外部工具。" : "每个版本使用相同模型和题单。作答时只提供版本指令与题目。"}</p>
      <div className={"grid " + (compare ? "two" : "")}>
        <div>
          <div className="flex between"><b>原版 · {artifact === "skill" ? "SKILL.md" : "Prompt"}</b><TextFile {...fileProps} label="读取原版文件" onLoad={setOriginal} /></div>
          <textarea aria-label="原版内容" className="textarea" rows={5} value={original} onChange={e=>setOriginal(e.target.value)} placeholder="粘贴原版指令，或从本地读取文件" />
        </div>
        {compare && <div>
          <div className="flex between"><b>第二版 · 手工提供</b><TextFile {...fileProps} label="读取第二版文件" onLoad={setSecond} /></div>
          <textarea aria-label="第二版内容" className="textarea" rows={5} value={second} onChange={e=>setSecond(e.target.value)} placeholder="粘贴需要比较的改版指令" />
        </div>}
      </div>
      {optimize && <label>优化目标<textarea className="textarea" rows={2} value={goal} onChange={e=>setGoal(e.target.value)} placeholder="描述希望改善的错误及须保留的行为" /></label>}
      <div className="head section-head"><h3>评分方式</h3><span className="tag">{kind === "judge" ? "模型判分" : "本地判分"}</span></div>
      <select className="input" aria-label="评分方式" value={kind} onChange={e=>setKind(e.target.value as GraderKind)}>
        {(Object.keys(GRADERS) as GraderKind[]).filter(k => (k !== "judge" || !replay) && (k !== "tool" || (artifact === "skill" && (mock || replay))))
          .map(k => <option key={k} value={k}>{GRADERS[k][0]}</option>)}
      </select>
      {kind === "numeric" && <div className="grid two tolerances">
        <label>绝对容差<input className="input" type="number" min="0" step="any" value={absTol} onChange={e=>setAbsTol(e.target.value)}/></label>
        <label>相对容差（0.001 表示 0.1%）<input className="input" type="number" min="0" step="any" value={relTol} onChange={e=>setRelTol(e.target.value)}/></label>
      </div>}
      <p className="task-hint">{GRADERS[kind][1]}{["rules","tool"].includes(kind) && <code>{GRADERS[kind][2]}</code>}</p>
      <div className="head section-head"><h3>评估用例 · {cases.length} / {explicit ? 96 : 50}</h3>
        <div className="flex"><TextFile {...fileProps} label="用 JSON 替换题单" onLoad={importCases}/>
          {explicit ? <button className="btn" onClick={() => setCases([blank()])}>移除分区题单</button> :
            <button className="btn" disabled={cases.length >= 50} onClick={() => setCases([...cases, blank()])}>＋ 添加用例</button>}</div>
      </div>
      <details className="case-template"><summary>查看题单格式</summary>
        <pre className="code-block">{JSON.stringify([{question: "题目", expected_answer: GRADERS[kind][2],
          baseline_answer: replay ? "原版输出" : undefined, candidate_answer: compare && replay ? "第二版输出" : undefined}], null, 2)}</pre>
        <small>JSON 数组，每个字段均为字符串。导入会替换当前全部用例。</small>
        {optimize && <p>手动分区时，每题额外提供 family_id（题族）和 partition（train、validation 或 locked_test）。同一题族只能放在一个分区。导入后只展示数量。</p>}
      </details>
      {explicit ? <p className="task-hint">已锁定分区 · 开发 {training} 题 · 验证 {count - training - locked} 题 · 验收 {locked} 题。重新导入可替换整份题单。</p> :
      <div className="case-list">{cases.map((row, i) =>
        <div key={i} className="task-case">
          <div className="flex between"><b>用例 {i + 1}</b>{cases.length > 1 && <button className="icon danger" aria-label={"移除用例 " + (i + 1)} onClick={() => setCases(cases.filter((_, j) => i !== j))}>×</button>}</div>
          <div className="grid two">
            {field(row, i, "question", "题目", "输入问题或任务")}
            {field(row, i, "expected_answer", kind === "rules" ? "规则对象" : kind === "tool" ? "预期工具轨迹" : "参考答案", GRADERS[kind][2])}
            {replay && field(row, i, "baseline_answer", "原版输出", "粘贴已收集的实际输出")}
            {replay && compare && field(row, i, "candidate_answer", "第二版输出", "粘贴同一题的第二版输出")}
          </div>
        </div>)}</div>}
      {optimize && <>
        <div className="head section-head"><h3>迭代预算</h3></div>
        <label>优化器<select className="input" value={choice}
          onChange={e => setChoice(e.target.value as OptimizerChoice)}>
          <option value="auto">自动选择 · {automatic === "pareto" ? "官方 GEPA Pareto" : "LoopRunner"}</option>
          <option value="skillopt" disabled={!canUseSkillOpt}>Microsoft SkillOpt · 局部修改与验证</option>
          <option value="pareto" disabled={!canUseGepa}>官方 GEPA · 保留逐题优势（Pareto）</option>
          <option value="legacy">LoopRunner · 原有策略</option>
          <option value="current_best" disabled={!canUseGepa}>官方 GEPA · 继续改进总分最高的版本</option>
        </select></label>
        <p className="task-hint">一次提交只运行所选策略。开发题用于改稿，验证题用于选稿。入选稿与原稿在独立题上验收后，再决定是否建议换稿。</p>
        {canUseGepa && <details className="case-template"><summary>研究演示 · 离线了解 GEPA 反思方式</summary><ReflectionDemo/></details>}
        {skillopt && <label>不可改动的原文片段（可选）
          <textarea className="textarea" rows={2} value={protectedText}
            onChange={e => setProtectedText(e.target.value)}
            placeholder="从原稿逐字复制，每行一个片段。包含该片段的整行都会保留。" />
        </label>}
        {!canUseSkillOpt && <p className="task-hint">SkillOpt 需要模型作答和本地评分。GEPA 还要求评测对象为 Prompt。</p>}
        <div className="grid two">
          {skillopt ? <label>普通步数上限（可选）<input className="input" type="number" min="1" value={skillStepLimit}
            placeholder="按开发题数自动计算" onChange={e=>setSkillStepLimit(e.target.value)}/></label>
          : <label>最大轮次<input className="input" type="number" min="1" value={maxRounds} onChange={e=>setMaxRounds(e.target.value)}/></label>}
          {skillopt ? <p className="task-hint">默认训练 4 个周期，每周期按每批最多 40 道开发题计算步数。跨周期复答和优化也消耗预算。手填上限不足时不会启动。</p> :
            official || explicit ? <p className="task-hint">每轮最多改写 1 次，先对比开发题，再验证入选版本。暂不支持暂停。</p> :
            <label>每轮候选数<input className="input" type="number" min="1" value={maxCandidates} onChange={e=>setMaxCandidates(e.target.value)}/></label>}
        </div>
        {limits && <div className="grid two">
          <label>作答上限（含验收和重试）<input className="input" type="number" min="1" value={targetLimit} onChange={e=>setTargetLimit(e.target.value)}/></label>
          <label>分析和改稿上限（含重试）<input className="input" type="number" min="1" value={editorLimit} onChange={e=>setEditorLimit(e.target.value)}/></label>
        </div>}
        {estimate && limits && <p className="task-hint">若每轮均进入验证，完成全部轮次与验收预计需 {estimate.full} 次作答、{Number(maxRounds)} 次改稿，未计重试。
          {(limits.max_target_calls < estimate.full || limits.max_optimizer_calls < Number(maxRounds)) && "当前上限可能使训练或验收提前结束。"}</p>}
        <p className="task-hint">{explicit && artifact === "skill" && !skillopt ? "已分区的 Skill 请手选 SkillOpt。" :
          count < 6 ? (official ? "官方优化器至少需要 6 道独立题。" : "不足 6 题，训练与验证共用题目。仅可演练，不作升级推荐。") :
          explicit ? `沿用导入分区。入选后两版共需 ${locked * 2} 次验收作答，计入本次预算。` :
          "约 60% 训练、20% 验证、20% 锁定验收。请避免放入同一题目的多个改写版本。"}</p>
      </>}
      {usesModel && <>
        <div className="head section-head"><h3>模型配置</h3><span className="tag">可能产生 API 费用</span></div>
        <div className="grid two">
          <label>Provider<input className="input" value={provider} onChange={e=>setProvider(e.target.value)} /></label>
          <label>模型名称<input className="input" value={model} onChange={e=>setModel(e.target.value)} /></label>
          <label>API Base<input className="input" value={apiBase} onChange={e=>setApiBase(e.target.value)} /></label>
          <label>Token 上限（可选）<input className="input" type="number" min="1" value={maxTokens} onChange={e=>setMaxTokens(e.target.value)} /></label>
        </div>
        <label>API Key（留空使用服务端配置）<input className="input" type="password" autoComplete="off" value={apiKey} onChange={e=>setApiKey(e.target.value)}/></label>
        <p className="task-hint">{optimize ? "自动迭代会调用模型分析和改写指令。" : "本次不自动改写。"}
          {explicit ? "限时 2 小时，Token 上限留空按 200 万计。" :
            skillopt ? "作答和优化共用 Token 预算，实际费用取决于模型和轮数。" : mock ? "模拟作答不调用模型。" : "计划作答 " + count * (compare ? 2 : 1) + (optimize ? " 次起，另含候选和验收。" : " 次。")}
          {kind === "judge" && "模型评分另计。"}</p>
      </>}
      {(warning || error) && <p className="form-error" role="alert">{warning || error}</p>}
      {created && <div className="card success-card" role="status">
        <div><b>Run #{created.id} · {unavailable ? "暂时无法查询状态" : phase === "completed" ? "已完成" : phase === "failed" ? "运行失败" : phase === "paused" ? "已暂停" : "正在运行"}</b>
          <p>{created.name} · {created.count} 题</p>
          {phase === "failed" && <p className="form-error">{status?.stop_reason}</p>}</div>
        {phase === "completed" && <a href={"#report/" + created.id}>查看报告 →</a>}
      </div>}
      <div className="form-actions flex between"><span className="muted">{usesModel ? "提交后将调用配置的模型" : "本地执行 · 无外部模型调用"}</span>
        <button className="btn primary" disabled={pending} onClick={start}>{pending ? "正在运行…" : modeInfo.submit}</button>
      </div>
    </div>}
  </section>;
}
