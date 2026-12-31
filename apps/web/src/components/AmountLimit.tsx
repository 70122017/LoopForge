// Parse yuan without a floating-point multiplication (e.g. 0.000249 × 1e6).
export function budgetInput(value: string): { max_micro_cny?: number } {
  const raw = value.trim();
  if (!raw) return {};
  const match = /^(\d+)(?:\.(\d{1,6}))?$/.exec(raw);
  if (!match) throw Error("金额上限请按元填写，最多保留 6 位小数。例如 0.5。");
  const amount = Number(match[1] + (match[2] ?? "").padEnd(6, "0"));
  if (!Number.isSafeInteger(amount) || amount < 1 || amount > 2147483647)
    throw Error("金额上限需在 0.000001 到 2147.483647 元之间。");
  return { max_micro_cny: amount };
}

export default function AmountLimit({ value, change, iteration = false }: {
  value: string; change: (value: string) => void; iteration?: boolean;
}) {
  return (
    <div>
      <label>
        {iteration ? "本次迭代金额上限" : "本批评测金额上限"}（元，可选）
        <input className="input" name="max_micro_cny" inputMode="decimal" value={value}
          onChange={(e) => change(e.target.value)} placeholder="例如 1.50" />
      </label>
      <small>
        {iteration ? "包含作答、改稿、重试和验收，初评不重复计入。" : "所有选中的模型合计，后续改稿单独确认。"}
        按所填单价控制，留空不设金额上限。
      </small>
    </div>
  );
}

const stops: Record<string, string> = {
  max_rounds: "已按计划完成迭代轮数",
  max_target_calls: "剩余作答次数不足以执行下一批",
  max_optimizer_calls: "剩余分析与改稿次数不足",
  max_tokens: "本次 Token 额度不足",
  max_seconds: "已达到运行时长上限",
  max_micro_cny: "剩余金额不足以预留下一批费用，已停止发送",
  provider_over_reservation: "服务商返回用量超过预留，已停止发送，请核对账单",
};
export function budgetReason(reason?: string | null) {
  const [type, limit] = (reason || "").split(":");
  return type === "budget_exhausted" ? stops[limit] : undefined;
}
