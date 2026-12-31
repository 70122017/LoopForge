import { path, type Evaluation, type WorkbookDelivery as Delivery, type WorkbookCheck as Check } from "../hooks/evaluation";

const variants = { V1: "原样另存", V2: "固定解题脚本" };
const labels: Record<string, string> = {
  formula_missing: "缺少公式", partial_formula_coverage: "公式覆盖不全",
  probe_mismatch: "变动后不符", baseline_mismatch: "原值重算不符", engine_missing: "缺少重算引擎",
  unverified_reference: "参考表无法校准", input_not_applied: "输入变动未生效",
  engine_timeout: "重算超时", target_error: "目标区含错误", source_input_mismatch: "输入值已变",
  blank: "未清空", no_fill: "仍有底色", preserve_value: "原值被改", font_name: "字体", font_size: "字号",
  "border.left": "左边框", "border.right": "右边框", "border.top": "上边框", "border.bottom": "下边框",
};

function verdict({ status, reason }: { status: Check["status"]; reason?: string }, kind: string) {
  if (status === "not_applicable") return "未要求";
  if (status === "pass") return <b className="good">通过</b>;
  if (status === "fail") return <b className="bad">{(reason && labels[reason]) || kind + "未满足"}</b>;
  return reason === "no_probe" ? "未设变动测试" : "未确认";
}

function Evidence({ row }: { row: Delivery }) {
  const { formula, format, output_sha } = row;
  const probe = formula.probe;
  const requirements = format.requirements;
  return (
    <details>
      <summary>{row.variant} · 查看证据</summary>
      <p>
        目标区 {row.target}，交付文件含公式 {formula.delivered_cells} 格，参考表含公式 {formula.reference_cells} 格。
        {probe.status === "unverified" && probe.reason !== "no_probe" &&
          "重算未确认，" + (labels[probe.reason] ?? probe.reason) + "。"}
      </p>
      {row.changes?.map(x => <p key={x.sheet + "!" + x.cell}>测试输入 · {x.sheet}!{x.cell} = {x.value}</p>)}
      {row.calibration?.status === "verified" && row.calibration.examples?.map(x =>
        <p key={x.cell}>参考表重算 · {x.cell}　{x.before} → {x.after}</p>)}
      {probe.examples?.map(x => <p key={x.cell}>交付表重算 · {x.cell}　{x.before} → {x.after}</p>)}
      {!!requirements.checked_cells && <p>
        按题面要求核对 {requirements.checked_cells} 格，{requirements.failed_cells} 格未满足。
        {requirements.examples.map(x => [x.sheet + "!" + x.cell,
          ...x.fields.map(f => labels[f] || f)].join(" ")).join("、")}
      </p>}
      <p>保护区 {row.protected}。保护区与原表有 {format.protected.changed_cells} 格样式差异，
        目标区与参考表有 {format.target.changed_cells} 格样式差异，表结构变化 {format.structure.changes} 项。
        这些差异只供复核。</p>
      <small>交付文件 SHA-256　{output_sha}</small>
    </details>
  );
}

export default function WorkbookReport({ report }: { report: Evaluation }) {
  const review = report.assessments.workbook;
  if (!review?.deliveries?.length || review.deliveries.length !== report.valid)
    return <p role="alert">交付记录不完整，暂时无法展示文件对照。</p>;

  const { calculator, deliveries } = review;
  const base = path(report.run_id);
  const ids = Array.from(new Set(deliveries.map(row => row.id)));
  return (
    <div className="ev">
      <div className="card ev-banner">
        <div className="ev-line">
          <div>
            <small>SpreadsheetBench · 公开开发题 · {ids.length} 题 · {report.valid} 份交付 · 离线费用 ¥0</small>
            <h2>工作簿执行与交付检查 · #{report.run_id}</h2>
            {report.task_name && <p>{report.task_name}</p>}
          </div>
          <div className="ev-actions">
            <small>XLSX 单独下载</small>
            <a className="btn" download href={base + "/export"}>导出评测记录 · JSON</a>
          </div>
        </div>
        <h4>官方评分 · 指定区域的值</h4>
        <div className="grid two">
          {(["V1", "V2"] as const).map(version => {
            const { passed, valid } = report.overall[version].business;
            const group = deliveries.filter(row => row.variant === version);
            const uncertain = group.filter(({ formula }) => formula.probe.status === "unverified" &&
              formula.probe.reason !== "no_probe").length;
            return <div key={version}>
              <strong>{version} {variants[version]}　通过 {passed}/{valid}</strong>
              <p>另查交付 · 公式未满足 {group.filter(r => r.formula.status === "fail").length} 份
                {uncertain > 0 && " · 重算未确认 " + uncertain + " 份"}
                {" · "}格式或保留要求未满足 {group.filter(r => r.format.requirements.status === "fail").length} 份
                {" · "}保护区值变化 {group.filter(r => r.protected_ok === false).length} 份</p>
            </div>;
          })}
        </div>
        <p>两版均实际生成工作簿，使用预设脚本，不调用模型。结果仅反映这次文件执行，不能据此判断模型或优化器的提升。</p>
        <small>重算引擎 · {calculator || "不可用，动态结果未确认"}</small>
      </div>
      <section className="card">
        <h3>独立交付检查</h3>
        <p>按题面核对公式、格式和内容保留要求。重算会改变一个输入，检查输出能否跟随变化。
          题面未要求公式时，重算仅供参考。交付检查不改变官方分数。</p>
        {ids.map(id => {
          const rows = deliveries.filter(row => row.id === id);
          return <article className="workbook-case" key={id}>
            <h4>#{id}　{rows[0].basis}</h4>
            <div className="ev-scroll">
              <table aria-label={"工作簿 " + id}>
                <thead><tr>
                  <th>版本</th><th>官方评分</th><th>公式要求</th><th>重算对照</th>
                  <th>格式与保留</th><th>保护区值</th><th>交付文件</th>
                </tr></thead>
                <tbody>
                  {rows.map(row => (
                    <tr key={row.trial_id} data-workbook={id} data-variant={row.variant}>
                      <td>{row.variant} {variants[row.variant]}</td>
                      <td>{row.official_ok ? <b className="good">通过</b> : <b className="bad">未通过</b>}</td>
                      <td>{verdict(row.formula, "公式")}</td>
                      <td>{verdict(row.formula.probe, "重算")}</td>
                      <td>{verdict(row.format.requirements, "格式")}</td>
                      <td>{row.protected_ok == null ? "未确认" : row.protected_ok ? "保留" : <b className="bad">值有变化</b>}</td>
                      <td><a href={base + "/workbooks/" + encodeURIComponent(row.trial_id)}
                        aria-label={"下载 XLSX · " + id + " " + row.variant}
                        download={"workbook-" + id + "-" + row.variant + ".xlsx"}>下载 XLSX</a></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <details><summary>查看原题</summary><p lang="en">{rows[0].instruction}</p></details>
            {rows.map(row => <Evidence key={row.trial_id} row={row} />)}
          </article>;
        })}
      </section>
    </div>
  );
}
