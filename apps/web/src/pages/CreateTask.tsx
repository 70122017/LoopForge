import { useEffect, useState } from "react";
import { api, OptimizationTestCase, RunInfo, useApi } from "../hooks/useApi";

const DEFAULT_CASES: OptimizationTestCase[] = [
  { question: "", expected_answer: "" },
  { question: "", expected_answer: "" },
];

const TERMINAL_RUN_PHASES = new Set(["completed", "failed", "paused"]);

const RUN_STATUS_LABELS: Record<string, string> = {
  submitted: "已提交，正在查询状态",
  created: "等待启动",
  completed: "优化已完成",
  failed: "优化启动后失败",
  paused: "优化已暂停",
};

export default function CreateTask() {
  const { loading, error, call } = useApi();
  const [projectName, setProjectName] = useState("");
  const [name, setName] = useState("");
  const [artifactType, setArtifactType] = useState<"prompt" | "skill">("prompt");
  const [artifactContent, setArtifactContent] = useState("");
  const [goal, setGoal] = useState("");
  const [testCases, setTestCases] = useState<OptimizationTestCase[]>(DEFAULT_CASES);
  const [maxRounds, setMaxRounds] = useState("2");
  const [maxCandidates, setMaxCandidates] = useState("2");
  const [maxTokens, setMaxTokens] = useState("");
  const [adapterType, setAdapterType] = useState("mock");
  const [provider, setProvider] = useState("openai");
  const [modelName, setModelName] = useState("deepseek-flash");
  const [apiBase, setApiBase] = useState("https://api.deepseek.com");
  const [apiKey, setApiKey] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);
  const [created, setCreated] = useState<{
    runId: number;
    taskId: number;
    name: string;
    caseCount: number;
  } | null>(null);
  const [runStatus, setRunStatus] = useState<RunInfo | null>(null);
  const [statusUnavailable, setStatusUnavailable] = useState(false);
  const runId = created?.runId;

  useEffect(() => {
    if (runId === undefined) return;

    let disposed = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const latest = await api.getRun(runId);
        if (disposed) return;
        setRunStatus(latest);
        setStatusUnavailable(false);
        if (TERMINAL_RUN_PHASES.has(latest.phase)) return;
      } catch {
        if (disposed) return;
        setStatusUnavailable(true);
      }
      timer = window.setTimeout(poll, 2000);
    };

    void poll();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
    };
  }, [runId]);

  const updateCase = (index: number, key: keyof OptimizationTestCase, value: string) => {
    setTestCases((items) => items.map((item, i) => (
      i === index ? { ...item, [key]: value } : item
    )));
  };

  const removeCase = (index: number) => {
    setTestCases((items) => items.filter((_, i) => i !== index));
  };

  const handleCreate = async () => {
    const validCases = testCases
      .map((item) => ({ question: item.question.trim(), expected_answer: item.expected_answer.trim() }))
      .filter((item) => item.question && item.expected_answer);
    if (!projectName.trim() || !name.trim() || !artifactContent.trim() || !goal.trim()) {
      setValidationError("请填写项目、任务、待优化内容和优化目标。");
      return;
    }
    if (validCases.length === 0) {
      setValidationError("至少需要一条问题和期望答案都完整的评估用例。");
      return;
    }
    setValidationError(null);
    setCreated(null);
    setRunStatus(null);
    setStatusUnavailable(false);
    const llm = {
      provider: provider.trim(),
      model_name: modelName.trim(),
      api_base: apiBase.trim(),
      api_key: apiKey,
    };
    const result = await call(() => api.runOptimization({
      project_name: projectName.trim(),
      task_name: name.trim(),
      artifact_type: artifactType,
      optimization_goal: goal.trim(),
      prompt_content: artifactContent,
      test_cases: validCases,
      max_rounds: Math.max(1, Number(maxRounds) || 2),
      max_candidates_per_round: Math.max(1, Number(maxCandidates) || 2),
      max_tokens: maxTokens ? Math.max(1, Number(maxTokens)) : undefined,
      adapter_type: artifactType === "skill" ? "mock_skill" : adapterType,
      llm,
      test_llm: llm,
    }));
    if (result) {
      setCreated({
        runId: result.run_id,
        taskId: result.task_id,
        name: name.trim(),
        caseCount: result.test_case_count,
      });
      try {
        localStorage.setItem("loopforge-last-run-id", String(result.run_id));
      } catch {}
    }
  };

  const phase = runStatus?.phase ?? "submitted";
  const statusLabel = RUN_STATUS_LABELS[phase] ?? "优化运行中";

  return (
    <section className="view active">
      <div className="hero">
        <div>
          <div className="eyebrow">Create optimization task</div>
          <h2>配置一次可复现的优化实验</h2>
          <p>提供优化对象、目标、评估案例与运行预算。</p>
        </div>
      </div>
      <div className="card form-card">
        <div className="head"><h3>优化对象</h3></div>
        <div className="grid two">
          <div className="group"><label>项目名称</label><input className="input" value={projectName} onChange={e => setProjectName(e.target.value)} placeholder="例如：客服分类系统" /></div>
          <div className="group"><label>任务名称</label><input className="input" value={name} onChange={e=>setName(e.target.value)} placeholder="例如：口语化分类优化" /></div>
        </div>
        <div className="group">
          <label>对象类型</label>
          <div className="flex" style={{gap:10}}>
            <button type="button" className={"btn" + (artifactType==="prompt"?" primary":"")} onClick={()=>setArtifactType("prompt")}>Prompt</button>
            <button type="button" className={"btn" + (artifactType==="skill"?" primary":"")} onClick={()=>setArtifactType("skill")}>Skills</button>
          </div>
        </div>
        <div className="group"><label>待优化内容</label><textarea className="textarea" rows={8} value={artifactContent} onChange={e=>setArtifactContent(e.target.value)} placeholder={artifactType === "prompt" ? "粘贴起始 Prompt" : "粘贴起始 SKILL.md"} /></div>
        <div className="group"><label>优化目标</label><textarea className="textarea" rows={3} value={goal} onChange={e=>setGoal(e.target.value)} placeholder="描述希望改善的失败模式和约束" /></div>

        <div className="head section-head"><h3>评估用例</h3><button type="button" className="btn" onClick={() => setTestCases((items) => [...items, { question: "", expected_answer: "" }])}>＋ 添加用例</button></div>
        <div className="case-list">
          {testCases.map((testCase, index) => (
            <div className="case-row" key={index}>
              <span className="case-index">{index + 1}</span>
              <input className="input" value={testCase.question} onChange={(e) => updateCase(index, "question", e.target.value)} placeholder="输入问题" />
              <input className="input" value={testCase.expected_answer} onChange={(e) => updateCase(index, "expected_answer", e.target.value)} placeholder="期望答案" />
              <button type="button" className="icon danger" onClick={() => removeCase(index)} aria-label="删除用例">×</button>
            </div>
          ))}
        </div>

        <div className="head section-head"><h3>运行配置</h3></div>
        <div className="grid config-grid">
          <div className="group"><label>最大轮次</label><input className="input" type="number" min="1" value={maxRounds} onChange={e=>setMaxRounds(e.target.value)} /></div>
          <div className="group"><label>每轮候选数</label><input className="input" type="number" min="1" value={maxCandidates} onChange={e=>setMaxCandidates(e.target.value)} /></div>
          <div className="group"><label>Token 上限（可选）</label><input className="input" type="number" min="1" value={maxTokens} onChange={e=>setMaxTokens(e.target.value)} /></div>
          {artifactType === "prompt" && (
            <div className="group"><label>被测 Adapter</label><select className="input" value={adapterType} onChange={e=>setAdapterType(e.target.value)}><option value="mock">Mock</option><option value="llm_classifier">LLM Classifier</option></select></div>
          )}
        </div>

        <div className="head section-head"><h3>优化模型</h3><span className="tag">密钥只用于本次请求</span></div>
        <div className="grid two">
          <div className="group"><label>Provider</label><input className="input" value={provider} onChange={e=>setProvider(e.target.value)} /></div>
          <div className="group"><label>模型名称</label><input className="input" value={modelName} onChange={e=>setModelName(e.target.value)} /></div>
        </div>
        <div className="group"><label>API Base</label><input className="input" value={apiBase} onChange={e=>setApiBase(e.target.value)} /></div>
        <div className="group"><label>API Key（留空时由服务端安全配置提供）</label><input className="input" type="password" autoComplete="off" value={apiKey} onChange={e=>setApiKey(e.target.value)} /></div>
        {validationError && <p className="form-error" role="alert">{validationError}</p>}
        {error && !validationError && <p className="form-error" role="alert">{error}</p>}
        {created && (
          <div className="card" role="status">
            <b>Run #{created.runId} · {statusLabel}</b>
            <p className="muted">任务「{created.name}」 · Task #{created.taskId} · {created.caseCount} 条评估用例</p>
            {phase === "failed" && (
              <p className="form-error">{runStatus?.stop_reason || "请在运行监控中查看错误。"}</p>
            )}
            {statusUnavailable && <p className="muted">任务已提交，暂时无法查询运行状态。</p>}
          </div>
        )}
        <div className="form-actions"><button className="btn primary" onClick={handleCreate} disabled={loading}>{loading ? "正在创建并启动..." : "创建并启动优化"}</button></div>
      </div>
    </section>
  );
}
