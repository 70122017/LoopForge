// The server pairs actual answers by (case, repeat). Never derive gains from scores or edit order.
type Attribution =
  | { status: "same_body" | "no_proposal" }
  | { status: "unmeasured"; missing?: ("original" | "parent" | "proposal")[] }
  | {
    status: "measured";
    new_repairs: number; restored: number; lost_repairs: number; new_harms: number; unchanged: number;
    critical_losses?: { case: string; repeat: number; fields: string[] }[];
  };

export interface EditEvidence {
  round: number;
  decision: string;
  candidate_id?: number;
  validation_batch?: number;
  parent_index?: number;
  pool_index?: number | null;
  attribution?: Attribution;
}

export interface RoundEvidence {
  round: number;
  decision?: string;
  parent_version_id?: number;
  proposal_version_id?: number;
  ordinary_version_id?: number;
  working_version_id?: number;
  attribution?: Attribution;
  slow_attribution?: Attribution | null;
}

export interface Evidence {
  attempts?: EditEvidence[];
  slow_updates?: EditEvidence[];
  batches?: { partition: string; candidate_id: number | null; scores: number[]; final_validation?: boolean }[];
}

export function validationLabel(search: Evidence, index: number | undefined, label: string, id?: number) {
  // The selection batch can belong to an earlier, identical candidate. A final retest is separate.
  const batch = index == null
    ? search.batches?.find(b => b.partition === "validation" && b.candidate_id === id && !b.final_validation)
    : search.batches?.[index];
  const scores = batch?.partition === "validation" ? batch.scores : undefined;
  return scores?.length && scores.every(x => x === 0 || x === 1)
    ? " · " + (index == null ? "验证" : label) + " " + scores.filter(x => x === 1).length + "/" + scores.length : "";
}

const names = {original: "原稿", parent: "父稿", proposal: "候选稿"};

function Cells({ data }: { data: Attribution }) {
  if (data.status !== "measured") {
    const missing = data.status === "unmeasured" && data.missing?.map(role => names[role]).join("、");
    return <td colSpan={6} className="muted">
      {data.status === "same_body" ? "与父稿同文，无法衡量改稿收益" : data.status === "no_proposal" ? "未提案"
        : "未测 · " + (missing ? "缺少" + missing + "的可比答卷" : "缺少可比答卷")}
    </td>;
  }
  const losses = data.critical_losses;
  return <>
    <td>{data.new_repairs}</td><td>{data.restored}</td><td>{data.lost_repairs}</td>
    <td>{data.new_harms}</td><td>{data.unchanged}</td>
    <td>{!losses ? "未测" : !losses.length ? "0 项" :
      <details>
        <summary>{losses.reduce((n, loss) => n + loss.fields.length, 0)} 项 · {losses.length} 题次</summary>
        {losses.map(loss => <p key={loss.case + ":" + loss.repeat}>
          #{loss.case} · 第 {loss.repeat} 遍 · {loss.fields.join("、")}
        </p>)}
      </details>}
    </td>
  </>;
}

const version = (id?: number) => id == null ? "未记录" : "版本 #" + id;

export default function IterationChanges({ search, rounds }: { search?: Evidence; rounds?: RoundEvidence[] }) {
  const attempts = search?.attempts ?? [];
  const skill = rounds?.some(r => r.attribution || r.slow_attribution);
  if (!skill && !attempts.some(step => step.attribution)) return null;

  function row(round: number, kind: string, from: string, to: string, decision: string,
    data: Attribution, event?: EditEvidence) {
    const validation = search && event?.validation_batch != null
      ? validationLabel(search, event.validation_batch, "验证") : "";
    return <tr key={round + kind} data-status={data.status}>
      <th scope="row">第 {round} 轮 · {kind}<br />{from}{data.status !== "no_proposal" && " → " + to}</th>
      <td>{skill && event?.candidate_id != null && <>候选 #{event.candidate_id}<br /></>}{decision}{validation}</td>
      <Cells data={data} />
    </tr>;
  }

  function skillRows(r: RoundEvidence) {
    const step = attempts.find(a => a.round === r.round);
    const slow = search?.slow_updates?.find(a => a.round === r.round);
    const action = r.decision === "accepted" ? "接受" : r.decision === "rejected" ? "拒稿"
      : r.attribution?.status === "no_proposal" ? "—" : "未完成";
    return [
      r.attribution && row(r.round, "普通更新", version(r.parent_version_id), version(r.proposal_version_id),
        action, r.attribution, step),
      r.slow_attribution && row(r.round, "慢更新", version(r.ordinary_version_id), version(r.working_version_id),
        "写入工作稿", r.slow_attribution, slow),
    ];
  }

  function gepaRow(step: EditEvidence) {
    if (!step.attribution) return null;
    const parent = step.parent_index == null ? undefined : attempts.find(a => a.pool_index === step.parent_index);
    const from = step.parent_index === 0 ? "原稿" : parent?.candidate_id ? "候选 #" + parent.candidate_id : "未记录";
    const action = step.pool_index != null ? "进入候选池" : step.candidate_id != null ? "拒稿" : "—";
    return row(step.round, "普通更新", from, step.candidate_id ? "候选 #" + step.candidate_id : "未记录",
      action, step.attribution, step);
  }

  return <section className="card skillopt-review">
    <div className="head"><h3>逐稿收益与交付风险</h3><span className="tag">独立验收</span></div>
    <p className="task-hint">按同题同遍对照原稿、实际父稿和候选稿。新增修复指原稿和父稿都答错、本稿答对。恢复指找回原稿答对的题。各轮不能相加。</p>
    <div className="ev ev-scroll">
      <table aria-label="逐稿收益与交付风险">
        <thead><tr><th>父稿 → 候选稿</th><th>官方处理与验证</th><th>新增修复</th><th>恢复原有正确</th>
          <th>丢失修复</th><th>新增误伤</th><th>整题不变</th><th>受保护项损失</th></tr></thead>
        <tbody>{skill ? rounds?.flatMap(skillRows) : attempts.map(gepaRow)}</tbody>
      </table>
    </div>
    <p className="task-hint">整题变化按题次计。丢失修复指父稿修好了原稿的错误、本稿又答错。新增误伤指两稿都答对、本稿答错。受保护项单列，包含字段与格式检查。</p>
  </section>;
}
