import { useState } from "react";
import { api, ReflectionDemoResult, useApi } from "../hooks/useApi";

export default function ReflectionDemo() {
  const { loading, error, call } = useApi();
  const [result, setResult] = useState<ReflectionDemoResult | null>(null);
  async function demo() {
    setResult(null);
    setResult(await call(api.reflectionDemo));
  }

  return <section className="reflection-demo" aria-label="反思方式演练">
    <div className="flex between">
      <div><b>GEPA Pareto · 两种反思方式</b>
        <small>仅使用 10 道虚构题，不读取下方表单，不调用外部模型。</small>
      </div>
      {result ? <button className="btn" onClick={() => setResult(null)}>收起结果</button> :
        <button className="btn sample-button" type="button" disabled={loading} onClick={demo}>
          {loading ? "正在本地演练…" : "运行离线反思对照"}
        </button>}
    </div>
    {error && <p role="alert" className="form-error">{error}</p>}
    {result && <DemoResult data={result}/>}
  </section>;
}

function DemoResult({ data }: {data: ReflectionDemoResult}) {
  const {standard, contrastive, example} = data;
  const pairs = contrastive.rounds.flatMap(round => round.pairs);
  const paired = pairs.filter(p => p.success_position != null).length;
  const extra = contrastive.reflection_input_chars - standard.reflection_input_chars;
  return <div className="demo-result" aria-live="polite">
    <div className="flex between">
      <b>离线演练完成 · 外部请求 {data.external_requests} 次</b>
      <span className="tag">官方 GEPA {data.gepa} · 模拟作答和改写</span>
    </div>
    <p>两组看到相同的开发题。正反案例组给 {pairs.length} 个错题中的 {paired} 个指定了相近正例，另外 {pairs.length - paired} 个沿用默认反馈。</p>
    <div className="grid two">
      <div><small>需要修复</small>{example.failure}</div>
      <div><small>需要保留</small>{example.success}</div>
    </div>
    <p>配对后会要求模型找出两题的区别，保留正确行为，再做最小修改。这个例子里，修复下降题时需要保留上升为正的规则。</p>
    <dl className="detail-list">
      {([["默认反思", standard], ["正反案例反思", contrastive]] as const).map(([label, arm]) =>
        <div key={label}><dt>{label}</dt><dd>{arm.target_calls} 次模拟作答 · {arm.reflection_calls} 次模拟改写 · 反思输入 {arm.reflection_input_chars} 字符</dd></div>)}
    </dl>
    <p>配对额外输入 {extra} 字符。两组使用相同的预设改写，下面只检查退化保护能否生效。</p>
    {contrastive.rounds.map((round, i) => <div className="demo-rewrite" key={i}>
      <span>第 {i + 1} 轮 · {data.scripted_rewrites[i]}</span>
      <strong>验证修复 {round.validation_fixed} 题 · 退化 {round.validation_regressed} 题 · {round.regression_passed ? "通过" : "拦截"}</strong>
    </div>)}
    <small>本次结果不代表真实模型的提升，未写入正式运行记录。</small>
  </div>;
}
