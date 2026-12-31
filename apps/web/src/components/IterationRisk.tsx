import { display, kinds, priorities, reasons, type Risk } from "./BusinessReview";

type Hit = {
  name: string;
  before: boolean | null;
  after: boolean | null;
  before_status: string;
  after_status: string;
};
type Pair = {
  position: number;
  before: boolean;
  after: boolean;
  protected: string[];
  critical: string[];
  hits: Hit[];
};
type RiskCount = {
  name: string;
  applicable: number;
  introduced: number;
  removed: number;
  persistent: number;
  unmeasured: number;
};
export type DeliveryRisk = {
  candidate_id: number | null;
  rules: Risk[];
  critical_fields: string[];
} & ({ status: "unmeasured" } | {
  status: "measured";
  fixed: number;
  harmed: number;
  protected_losses: number;
  critical_losses: number | null;
  risks: RiskCount[];
  pairs: Pair[];
});

export function RuleLabel({ rule }: { rule: Risk }) {
  return <><strong>{rule.name}</strong> · {priorities[rule.priority]} · {rule.field}{kinds[rule.kind]}
    {rule.where && <>（参考值 {rule.where} = {display(rule.equals)}）</>}</>;
}

function checkName(path: string) {
  if (path === "$") return "整体结构与值";
  if (path === "#numeric") return "数值格式";
  if (path === "#json") return "JSON 格式";
  return path.replace(/^\//, "").replace(/#keys$/, " 字段集合").replace(/#length$/, " 数组长度")
    .replace(/~2/g, "#").replace(/~1/g, "/").replace(/~0/g, "~").trim();
}

export default function IterationRisk({ data }: { data: DeliveryRisk }) {
  const measured = data.status === "measured";
  return <section className="card skillopt-review" data-testid="iteration-business-risk">
    <div className="head"><h3>业务风险 · 独立验收</h3>
      <span className="tag">{data.candidate_id ? "原稿 → 候选 #" + data.candidate_id : "无入选候选稿"}</span>
    </div>
    {!measured ? <>
      <p>未测。没有两份不同正文的完整验收答卷，无法判断修复和误伤。</p>
      {data.rules.map(rule => <p key={rule.name}><RuleLabel rule={rule} /></p>)}
    </> : <>
      <div className="ev-facts">
        <span>共 {data.pairs.length} 题</span>
        <span>整题修复 {data.fixed} 题</span>
        <span>整题误伤 {data.harmed} 题</span>
        <span>受保护项损失 {data.protected_losses} 题</span>
        <span>关键字段损失 {data.critical_losses == null ? "未指定" : data.critical_losses + " 题"}</span>
      </div>
      <p className="task-hint">受保护项按原评分器核对字段和格式，包含两稿都答错时丢失的检查项。
        {data.critical_fields.length > 0 && <>本次指定的关键字段为 {data.critical_fields.join("、")}。</>}
        各项可能涉及同一道题。</p>
      {!!data.rules.length && <>
        <div className="ev ev-scroll">
          <table aria-label="冻结的业务风险">
            <thead><tr><th>规则</th><th>适用</th><th>新增</th><th>消除</th><th>持续</th><th>无法判断</th></tr></thead>
            <tbody>{data.rules.map(rule => {
              const r = data.risks.find(item => item.name === rule.name);
              return <tr key={rule.name}><td><RuleLabel rule={rule} /></td>
                {!r?.applicable ? <td colSpan={5}>无适用题</td> : <>
                  <td>{r.applicable}</td>
                  {r.applicable === r.unmeasured ? <td colSpan={3}>未测</td>
                    : <><td>{r.introduced}</td><td>{r.removed}</td><td>{r.persistent}</td></>}
                  <td>{r.unmeasured}</td>
                </>}
              </tr>;
            })}</tbody>
          </table>
        </div>
        <p className="task-hint">按参考值筛选适用题。数值缺失、格式或类型错误时无法判断偏高或偏低。风险统计不改分。</p>
      </>}
      <details>
        <summary>按验收分区顺序查看每题变化</summary>
        <div className="ev ev-scroll">
          <table aria-label="验收逐题风险">
            <thead><tr><th>序号</th><th>整题</th><th>丢失的检查项</th><th>丢失的关键字段</th><th>适用风险 · 原稿 → 候选</th></tr></thead>
            <tbody>{data.pairs.map(p => <tr key={p.position}>
              <td>{p.position}</td>
              <td>{p.before ? p.after ? "均正确" : "误伤" : p.after ? "修复" : "均错误"}</td>
              <td>{p.protected.map(checkName).join("、") || "—"}</td>
              <td>{p.critical.join("、") || "—"}</td>
              <td>{p.hits.length ? p.hits.map(h => <div key={h.name}>{h.name} · {reasons[h.before_status]} → {reasons[h.after_status]}
                {h.before == null || h.after == null ? "（无法判断）" : h.after ? h.before ? "（持续）" : "（新增）" : h.before ? "（消除）" : ""}
              </div>) : data.rules.length ? "不适用" : "未配置"}</td>
            </tr>)}</tbody>
          </table>
        </div>
      </details>
    </>}
  </section>;
}
