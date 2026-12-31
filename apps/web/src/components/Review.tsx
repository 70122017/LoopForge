import {ArchiveFile,openSnapshot} from "./ArchiveFile";
import { useEffect, useState } from "react";
import { api, BaselineReview, Candidate, Comparison, Outcome } from "../hooks/useApi";

const outcomeLabels = {
  fixed: "修复", regressed: "退化", failed: "均未通过", kept: "均通过", missing: "缺失",
};
const splits: Record<string, string> = {
  all: "全部", dev: "开发集", validation: "验证集", holdout: "独立验收", regression: "回归集",
  fixed: "固定评测集", history: "历史题目（未划分）", demo: "训练与验证共用",
};
const reasons: Record<string, string> = {
  ok: "通过", wrong_answer: "答案不符", missing: "未执行", error: "执行失败", timeout: "超时",
  unavailable: "缺少答案", low_score: "质量分未达标", missing_score: "评分不完整",
  invalid_json: "JSON 格式不合法", json_mismatch: "JSON 结构或值不符", invalid_number: "缺少有效数值",
  out_of_tolerance: "超出容差", missing_keys: "缺少必需字段", no_answer: "无回答",
  required_text: "缺少必含词", forbidden_text: "包含禁用词", too_long: "超过字数上限", tool_mismatch: "工具或参数不符",
  check_failed: "检查未通过", missing_check: "缺少检查记录",
};
const verdicts: Record<string, string> = { keep: "保留原版", review: "建议复核", demo: "仅供演示", diagnostic: "离线诊断" };
const fmt = (value: unknown) => typeof value === "string" ? value : JSON.stringify(value, null, 2) ?? "—";
const percent = (value: number | null) => value == null ? "—" : (value * 100).toFixed(1) + "%";
const number = (value: number | null) => value == null ? "—" : value.toLocaleString("zh-CN", { maximumFractionDigits: 8 });

function download(review: Comparison | BaselineReview) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(review, null, 2)], {type: "application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = !("candidate" in review) ? "run-" + review.run_id + "-baseline.json"
    : review.run_id ? "run-" + review.run_id + "-candidate-" + review.candidate_id + (review.rescored ? "-json" : "") + ".json"
      : "review-" + review.sha256?.slice(0, 10) + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function Evidence({ data }: { data: Comparison }) {
  const [split, setSplit] = useState(data.splits.holdout?.paired ? "holdout" : "all");
  const [outcome, setOutcome] = useState<Outcome | "all">("all");
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState(10);
  const stats = data.splits[split];
  const rows = data.rows.filter(row => (split === "all" || row.split === split)
    && (outcome === "all" || row.outcome === outcome)
    && (row.id + " " + row.title).toLowerCase().includes(query.trim().toLowerCase()));
  const options = Object.keys(data.splits);
  const gap = stats.net_pp;
  const outcomes = Object.keys(outcomeLabels) as Outcome[];

  return <>
    {data.verdict && <p><b>{verdicts[data.verdict]}</b>　{data.reasons?.join(" ")}</p>}
    <p className="muted">{data.note}</p>
    <div className="flex between review-tools">
      {options.length > 2 ?
        <select className="input" aria-label="题目划分" value={split} onChange={e => {
          setSplit(e.target.value); setLimit(10); setOutcome("all"); setQuery("");
        }}>{options.map(s => <option value={s} key={s}>{splits[s]}</option>)}</select>
        : <span className="tag">{splits[options.find(s => s !== "all") || "all"]}</span>}
      <span className="muted">有效配对 {stats.paired} / {stats.planned} · 同题通过率变化 {gap == null ? "—" : (gap > 0 ? "+" : "") + gap.toFixed(1) + " 个百分点"}</span>
    </div>
    {stats.cases != null && stats.families != null && stats.fixed_families != null &&
      <p className="muted">共 {stats.cases} 题 · {stats.families} 个题族 · 修复涉及 {stats.fixed_families} 个题族</p>}
    <div className="review-summary">
      {(["baseline", "candidate"] as const).map(side => {
        const count = stats[side].paired_correct;
        const rate = stats.paired ? count / stats.paired : null;
        return <div key={side}>
          <span>{side === "baseline" ? "基线" : "候选"} · {data[side]}</span>
          <div className="bar"><span style={{ width: percent(rate ?? 0) }} /></div>
          <b>{stats.paired ? count + " / " + stats.paired + "　" + percent(rate) : "暂无配对"}</b>
        </div>;
      })}
    </div>
    <div className="flex review-tools" aria-label="按结果筛选">
      {(["all", ...outcomes] as const).map(key => <button key={key} className={"btn outcome " + key}
        aria-pressed={outcome === key} onClick={() => {setOutcome(key); setLimit(10);}}>
        {key === "all" ? "全部 " + stats.planned : outcomeLabels[key] + " " + stats[key]}
      </button>)}
      <input className="input review-search" type="search" placeholder="搜索题号或题目" aria-label="搜索题号或题目" value={query} onChange={e => {setQuery(e.target.value); setLimit(10);}} />
    </div>
    <div className="review-list">
      {rows.length === 0 && <p className="muted">没有符合当前筛选的题目。</p>}
      {rows.slice(0, limit).map(r => <details key={r.id + "/" + r.repeat}>
        <summary><span className={"outcome " + r.outcome}>{outcomeLabels[r.outcome]}</span>
          <span className="muted">#{r.id}{(data.repeats ?? 1) > 1 && " · 第 " + r.repeat + " 次"}</span>
          <span className="question">{r.title || "查看回答"}</span>
        </summary>
        {data.source === "run" && r.split === "holdout" ? <p className="muted">锁定验收题仅展示通过状态，题面与答案已隐藏。</p> : <>
          <p>{r.title}</p>
          <div className="grid two">
            {(["baseline", "candidate"] as const).map(side => <div key={side}>
              <strong>{side === "baseline" ? "基线" : "候选"} · {reasons[r[side].reason] || r[side].reason}</strong>
              <pre className="code-block">{fmt(r[side].answer)}</pre>
              {Object.entries({...r[side].scores, ...r[side].checks}).map(([key, value]) =>
                <div className="muted" key={key}>{key}　{String(value)}</div>)}
            </div>)}
          </div>
          <b>参考答案</b><pre className="code-block">{fmt(r.expected)}</pre>
        </>}
      </details>)}
      {rows.length > limit && <button className="btn" onClick={() => setLimit(limit + 20)}>查看更多（剩余 {rows.length - limit} 条）</button>}
    </div>
    <details className="review-usage">
      <summary>查看耗时、Token 与稳定性</summary>
      <div className="grid two">
        {(["baseline", "candidate"] as const).map(side => {
          const m = stats[side];
          return <div key={side}><b>{data[side]}</b>
            <p>输入 / 输出 Token　{number(m.input_tokens)} / {number(m.output_tokens)}</p>
            <p>耗时 P50 / P95　{number(m.p50_ms)} / {number(m.p95_ms)} ms</p>
            <p>费用（元）　{number(m.cost_cny)}　通过状态翻转率　{percent(m.flip_rate)}</p>
          </div>;
        })}
      </div>
      <small className="muted">缺少完整记录的指标显示为 —，单次执行无法测量翻转率。</small>
    </details>
    <button className="btn" onClick={() => download(data)}>导出逐题结果 JSON</button>
  </>;
}

export function SingleReview({ run }: { run: number }) {
  const [data, setData] = useState<BaselineReview>();
  const [errorsOnly, setErrorsOnly] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    api.baseline(run).then(d => { if (active) setData(d); })
      .catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [run]);
  if (error) return <p className="card error-card">{error}</p>;
  if (!data) return <p>正在读取逐题记录…</p>;
  const passed = data.rows.filter(r => r.baseline.passed).length;
  const missing = data.rows.filter(r => r.baseline.passed == null).length;
  const visible = data.rows.filter(r => !errorsOnly || !r.baseline.passed);
  return <section className="card review">
    <div className="head"><h3>逐题结果</h3><span className="tag">通过 {passed} / {data.rows.length} · 缺失 {missing}</span></div>
    <p className="muted">{data.note}</p>
    <div className="flex review-tools baseline-filter">
      <button className="btn" aria-pressed={!errorsOnly} onClick={()=>setErrorsOnly(false)}>全部 {data.rows.length}</button>
      <button className="btn" aria-pressed={errorsOnly} onClick={()=>setErrorsOnly(true)}>未通过与缺失 {data.rows.length-passed}</button>
    </div>
    <div className="review-list">{visible.length === 0 && <p>没有未通过或缺失的题目。</p>}
      {visible.map(row => <details key={row.id}>
        <summary>
          <span className={row.baseline.passed ? "ok" : "bad"}>{reasons[row.baseline.reason] || row.baseline.reason}</span>
          <span className="muted">#{row.id}</span><span className="question">{row.title}</span>
        </summary>
        {row.split === "holdout" ? <p className="muted">锁定验收的题目和答案已隐藏。</p> : <>
          <p>{row.title}</p>
          <div className="grid two">
            <div><b>实际输出</b><pre className="code-block">{fmt(row.baseline.answer)}</pre></div>
            <div><b>参考答案或规则</b><pre className="code-block">{fmt(row.expected)}</pre></div>
          </div>
          {row.baseline.scores?.accuracy != null && <small className="muted">质量分 {number(row.baseline.scores.accuracy)}</small>}
        </>}
      </details>)}
    </div>
    <button className="btn" onClick={()=>download(data)}>导出逐题结果 JSON</button>
  </section>;
}

export function RunReview({ run, candidates, requested, recommended, winner }: {
  run: number; candidates: Candidate[]; requested?: number; recommended?: number | null; winner?: number;
}) {
  const selected = requested || recommended || winner || candidates[0]?.id;
  const [data, setData] = useState<Comparison>();
  const [rescore, setRescore] = useState(false);
  const [error, setError] = useState("");
  const valid = candidates.some(c => c.id === selected);
  useEffect(() => {
    if (!selected || !valid) return;
    let active = true;
    setData(undefined);
    setError("");
    api.compare(run, selected, rescore).then(d => { if (active) setData(d); })
      .catch(e => { if (active) setError(e.message); });
    return () => { active = false; };
  }, [run, selected, valid, rescore]);
  return <section className="card review">
    <div className="head">
      <h3>与基线逐题对比</h3>
      <select className="input" aria-label="对比候选" value={selected} onChange={e => {
        window.location.hash = "report/" + run + "/" + e.target.value;
      }}>
        {!valid && <option value={selected}>请选择本次运行的候选</option>}
        {candidates.map(c => <option value={c.id} key={c.id}>#{c.id} · {c.version_label} · {c.mutation_strategy === "manual" ? "手工提供" : "第 " + c.round_number + " 轮"}{c.id === recommended ? "（原运行推荐）" : c.id === winner ? "（验证入选）" : ""}</option>)}
      </select>
    </div>
    {(data?.can_rescore || rescore) && <div className="flex review-tools">
      <button className="btn" aria-pressed={!rescore} onClick={()=>setRescore(false)}>原始文本匹配</button>
      <button className="btn" aria-pressed={rescore} onClick={()=>setRescore(true)}>按 JSON 结构复算</button>
      <small className="muted">只读复查 · 不会覆盖原报告</small>
    </div>}
    {!valid ? <p>该候选不属于此运行。</p> : error ? <p className="form-error">{error}</p>
      : data?.candidate_id === selected ? <Evidence key={selected} data={data} /> : <p>正在读取逐题记录…</p>}
  </section>;
}

export function ArchivedReviews() {
  const [archive, setArchive] = useState<Comparison[]>([]);
  const [index, setIndex] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);
  useEffect(() => {
    let active = true;
    api.archive().then(list => { if (active) setArchive(list); })
      .catch(e => { if (active) setError(e.message); })
      .finally(() => { if (active) setBusy(false); });
    return () => { active = false; };
  }, []);
  const [snapshot,save]=useState<Awaited<ReturnType<typeof openSnapshot>>>(null)
  async function add(file: File) {
    save(null);
    setBusy(true); setError("");
    try {
      if(file.size>64*1024*1024) throw Error("归档超过 64 MiB，请用运行编号查看")
      const opened=await openSnapshot(file);
      if(opened){save(opened);return}
      if (file.size > 2 * 1024 * 1024) throw new Error("文件不能超过 2 MiB");
      const review = await api.check(file);
      setArchive([...archive, review]); setIndex(archive.length);
    } catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  }
  const data = archive[index];
  return <section className="card review">
    <div className="head">
      <h3>历史实验与导入</h3>
      <select className="input" aria-label="选择历史实验" disabled={busy} value={snapshot||error?"":index} onChange={e => {save(null);setError("");setIndex(Number(e.target.value))}}>
        {(snapshot||error)&&<option value="" disabled>{snapshot?"已导入文件":"请选择历史实验"}</option>}
        {archive.map((d, i) => <option key={i} value={i}>{d.kind} · {d.title}{d.source === "simulation" ? "（模拟）" : ""}</option>)}
      </select>
    </div>
    <div className="flex review-tools">
      <a href="/api/evaluations/template" download>下载模板</a>
      <label className="btn">导入评测 JSON<input className="review-upload" type="file" disabled={busy} accept=".json,application/json" onChange={e => {
        const file = e.target.files?.[0]; if (file) void add(file); e.target.value = "";
      }} /></label>
      <small className="muted">支持完整归档、当前对比和旧版评测模板。导入只在本页查看，不写入数据库。</small>
    </div>
    {error && <p className="form-error">{error}</p>}
    {busy && <p>正在读取…</p>}
    {snapshot&&<ArchiveFile snapshot={snapshot}/>}{!busy&&!error&&!snapshot&&data && <><p className="muted">{data.model} · 每题 {data.repeats} 次</p><Evidence key={index} data={data} /></>}
  </section>;
}
