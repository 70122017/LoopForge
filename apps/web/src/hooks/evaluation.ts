import { sessionHeaders } from "./session";
import { useEffect, useState } from "react";

export interface Entry {
  run_id: string;
  source: "automatic" | "deepseek" | "simulation" | "imported" | "historical" | "workbook";
  businesses: string[];
  variants: string[];
  skill_arms: string[];
  repeats: number;
  planned: number;
}
export type Mode = "deepseek" | "simulation" | "imported" | "agent_execution";
export type Framework = { pi?: string; opencode?: string } | null;
export function agentLabel(framework?: Framework) {
  if (framework?.pi) return "Pi " + framework.pi;
  if (framework?.opencode) return "OpenCode " + framework.opencode;
  return "";
}
export interface Plan {
  plan_id: string;
  seal: string;
  preview: {
    project_id: number;
    name: string;
    business: string;
    cases: number;
    repeats: number;
    planned: number;
    grader: string;
    disclosure?: string;
    configured_model: string;
    framework: Framework;
    permissions: Record<string, unknown>;
    limits: { requests: number; micro_cny: number };
    variants: Record<string, { tools: string[] }>;
    manifest: Record<string, string>;
    mode: Mode;
  };
  template: { case: string; repeat?: number; candidate?: string; contract?: string; answer: null }[];
}
export interface Progress {
  run_id: number;
  project_id: number;
  stage: string;
  state: string;
  planned: number;
  done: number;
  reason?: string;
  event_id: number;
  owner: string | null;
  queued_seconds: number | null;
  last_event_at: string;
  elapsed_in_stage: number;
  max_micro_cny?: number | null;
  billing?: { requests: number; pending: number; micro_cny: number|null; input: number; output: number } | null;
  automatic?: boolean;
  text_api?:string|null;
  simulation: boolean;
  workbook?: boolean;
  agent_execution?: boolean;
  framework: Framework;
  paired: boolean;
  variant_count?:number;
}
type Usage = { calls: number; input: number; output: number; seconds: number; micro_cny: number|null };
export type Dimensions = {
  business: {
    passed: number;
    valid: number;
    accuracy: number;
    correct_fields: number;
    fields: number;
    all_repeats_correct: number;
    complete_cases: number;
    mixed: number | null;
    extra_fields: number;
  };
  routing: {
    observed: number;
    attempted_trials: number;
    verified_loads: number;
    loaded: number;
    missed: number;
    false_trigger: number;
    not_triggered: number;
    positive_pass_after_load: number;
  } | null;
  execution: {
    observed: number;
    actions: number;
    allowed_successes: number;
    failed_actions: number;
    out_of_scope: number;
    blocked: number;
    input_preserved: number;
    read_before_write: number;
    readback: Record<string, number>;
  } | null;
  delivery: {
    observed: number;
    status: Record<string, number>;
    consistent_but_incorrect: number;
    conflicting_fields: number;
  } | null;
  cost:
    | (Usage & {
        mean_seconds: number;
        p95_seconds: number;
        micro_cny_per_success: number | null;
        latency_scope: string;
      })
    | null;
  within_fixed?: number;
  within_harmed?: number;
  within_harmed_fields?: number;
};
export type WorkbookCheck = { status: "pass" | "fail" | "unverified" | "not_applicable"; reason: string };
type Recalculation = { examples?: { cell: string; before: string; after: string }[] };
export type WorkbookDelivery = {
  trial_id: string;
  id: string;
  variant: "V1" | "V2";
  instruction: string;
  basis: string;
  official_ok: boolean;
  protected_ok: boolean | null;
  target: string;
  protected: string;
  output_sha: string;
  changes?: { sheet: string; cell: string; value: string | number }[];
  calibration?: Recalculation & { status: "verified" | "unverified" | "not_applicable" };
  formula: WorkbookCheck & {
    delivered_cells: number;
    reference_cells: number;
    probe: WorkbookCheck & Recalculation;
  };
  format: {
    requirements: {
      status: WorkbookCheck["status"];
      checked_cells: number;
      failed_cells: number;
      examples: { sheet: string; cell: string; fields: string[] }[];
    };
    protected: { changed_cells: number };
    target: { changed_cells: number };
    structure: { changes: number };
  };
};
export type WorkbookAssessment = { calculator: string | null; deliveries: WorkbookDelivery[] };
type WriteStatus = "clean" | "recovered" | "restored" | "regressed" | "relapsed" | "unresolved" | "no_file";
type AgentOutcomes = {
  trials: number;
  official_passes: number;
  initially_wrong: number;
  write_outcomes: Partial<Record<WriteStatus, number>>;
  protected_checked: number;
  protected_incidents: number;
  protected_restored: number;
  protected_unresolved: number;
  reset_verified: number;
  workspace_changes: number;
  tool_failures: number;
  tool_recovered: number;
  tool_recovery_opportunities: number;
  reply_vs_file: Record<string, number>;
};
type AgentArm = {
  by_trigger: { should_load: AgentOutcomes; should_not_load: AgentOutcomes };
  routing: Dimensions["routing"];
  delivery: NonNullable<Dimensions["delivery"]>;
  execution: NonNullable<Dimensions["execution"]> & { writes: number };
};
export type AgentTrial = {
  key: Key;
  trial_id: string;
  family: string;
  positive: boolean;
  status: WriteStatus;
  routing: Trial["route"];
  execution: { recovered: number; recovery_opportunities: number; failed_actions: number };
  delivery: { status: string; file_sha256?: string | null };
  file_correct: boolean;
  reward: { overall: number; input_preserved: number };
  workspace: { reset_verified: boolean; unexpected_change: boolean } & Record<string, boolean | number>;
  input_verifier_disagreement: boolean;
  protected: { assessed: boolean; violated: string[]; restored: string[]; remaining: string[] };
  writes: {
    passed: boolean; fields: Trial["fields"]; extra: string[];
    fixed: string[]; lost: string[]; protected_errors: string[];
  }[];
};
type AgentAssessment = {
  protocol: string;
  transport: string;
  independent_tasks: number;
  families: number;
  local_gateway_calls: number;
  official: { scored_attempts: number };
  outcomes: AgentOutcomes;
  arms: { C: AgentArm; D: AgentArm };
  rows: AgentTrial[];
};
export interface Evaluation extends Entry {
  task_name?:string;
  target?:"prompt"|"skill";
  grader?:string;
  abs_tol?:number;
  seal: string;
  model: string | null;
  cases: number;
  complete: boolean;
  valid: number;
  totals: Usage | null;
  overall: Record<string, Dimensions>;
  by_business: Record<string, Record<string, Dimensions>>;
  by_skill: Record<string, Record<string, Dimensions>>;
  by_scope: Record<string, Record<string, Dimensions>>;
  assessments: Partial<Record<"human" | "model", { status: string; reviews?: number }>> & {
    workbook?: WorkbookAssessment;
    agent_execution?: AgentAssessment;
  };
  offline_file_checks: Record<
    string,
    { total: { files: number; flagged_wrong: number; missed_wrong: number; false_alert: number } }
  >;
  offline: { external_calls: number; micro_cny: number };
  limits: { requests: number; micro_cny: number } | null;
  framework: Framework;
  permissions: unknown;
  plan_sha: unknown;
  skill_sha: unknown;
}
type Key = { business: string; case: string; repeat: number; candidate: string; partition: string };
export type Trial = {
  key: Key;
  variant: string;
  trial_id: string;
  passed: boolean;
  positive: boolean;
  usage: Usage | null;
  fields: Record<string, string>;
  extra: string[];
  route: { outcome: string; attempts: number; loads: number; timing: string } | null;
  execution: { readback: string; failed_actions: number; input_preserved: boolean } | null;
  delivery: { status: string; conflicts: Record<string, unknown> } | null;
};
export interface Detail extends Trial {
  answer: string;
  final_reply: string | null;
  input: unknown;
  prompt: string;
  trace: string | null;
  family: string;
  ledger: string;
  call_numbers: number[];
  file_sha256: string | null;
  input_sha: string;
  grader_sha: string;
  events: {
    turn: number;
    tool: string;
    file?: string;
    success: boolean;
    allowed: boolean;
    content?: string;
    body_verified?: boolean;
  }[];
  correction: unknown;
  offline_file_check: unknown;
  assessments: unknown[];
}
export type Pair = {
  metrics: {
    comparable: number;
    fixed: number;
    harmed: number;
    fixed_fields: number | null;
    harmed_fields: number | null;
    fixed_both_failed: number | null;
    harmed_both_failed: number | null;
  };
  changes: {
    before_id: string;
    after_id: string;
    key: Key;
    before: boolean;
    after: boolean;
    gained: string[];
    lost: string[];
    extra_before: string[];
    extra_after: string[];
  }[];
  net_questions: { better: number; worse: number; same: number };
};
export type Page = { total: number; offset: number; limit: number; items: Trial[] };

const names: Record<string, string> = {
  V0:"无指令对照",
  V1: "V1 · 原稿",
  V2: "V2 · 第二稿",
  A: "纯模型",
  B: "固定 Skill",
  C: "无 Skill",
  D: "可调用 Skill",
  baseline: "原始 Agent",
  readback: "自主回读",
  checked: "工具辅助",
  workbook: "业务案例",
  rental: "设备租赁",
  airing: "节目排播",
  "fund-election": "基金登记",
  "cold-receipt": "冷链到货",
  "p2-reliability-02": "Agent 回读与纠错",
  "p1-matrix-02": "Skill 与 Harness 对照",
  "p1-fund-simulation": "基金登记 · 脚本模拟",
  "p3-agent-execution-01": "门店排期 · Agent 执行",
  "store-roster": "门店排期",
  "library-transfer": "图书调拨",
  agent_execution: "Agent 执行",
  historical: "历史实测",
  automatic:"自动评测",
  running:"执行中",
  deepseek: "DeepSeek 在线实测",
  direct: "模型直接作答",
  simulation: "脚本模拟",
  imported: "导入答卷",
  queued: "排队中",
  validating: "核验计划",
  sandbox: "沙箱执行",
  sandbox_V1: "原稿沙箱",
  sandbox_V2: "第二稿沙箱",
  workbooks: "执行工作簿",
  scoring: "核对与评分",
  completed: "已完成",
  failed: "执行失败",
  loaded: "正确加载",
  missed: "漏加载",
  false_trigger: "误加载",
  not_triggered: "正确跳过",
  partial_match: "部分吻合",
  full_match: "完整一致",
  ambiguous: "含糊",
  conflict: "回复冲突",
  no_claim: "未声明结果",
  invalid_file: "无效文件",
  missing_file: "无文件",
  no_write: "未写入",
  invalid_object: "无有效对象",
  not_read: "未回读",
  verified: "回读一致",
  different: "回读不符",
  unverified: "未核实",
  correct: "正确",
  missing: "缺失",
  wrong_type: "类型错",
  wrong_value: "值错",
  after_input: "读完输入后",
  same_message: "与读取同时",
  before_input: "读取前",
  not_attempted: "未尝试",
};
export const label = (id: string) => (Object.hasOwnProperty.call(names, id) ? names[id] : id);
export const arm = (id: string) => (["A", "B", "C", "D"].includes(id) ? id + " · " + label(id) : label(id));
export const money = (micro: number | null | undefined) =>
  micro == null ? "—" : "¥" + (micro / 1e6).toFixed(6);
export const path = (id: string | number) => "/api/runs/" + encodeURIComponent(id) + "/evaluation";
export const archives = "/api/evaluations/archives";
export const format = (data: unknown) => JSON.stringify(data, null, 2);
export function query(values: Record<string, string | number>) {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(values)) if (value !== "") params.set(key, String(value));
  return "?" + params;
}
export class RequestError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
export async function request<T>(
  url: string,
  body?: unknown,
  signal?: AbortSignal,
  method = "POST",
): Promise<T> {
  const res = await fetch(url, {
    signal,
    ...(body === undefined
      ? {}
      : {
          method,
          headers: { "Content-Type": "application/json", ...sessionHeaders() },
          body: JSON.stringify(body),
        }),
  });
  if (res.status === 401 && url !== "/api/auth/me" && url !== "/api/auth/login")
    window.dispatchEvent(new Event("lf-expired"));
  const value = await res.json().catch(() => null);
  if (!res.ok || value === null) {
    const detail = value?.detail;
    const msg = typeof detail === "string" ? detail : detail?.issue || "无法读取数据，请检查原站 API 服务。";
    throw new RequestError(res.status, msg);
  }
  return value as T;
}
// Changing a filter never shows the previous query's scores, even for a single render.
export function useQuery<T>(url: string | null, version = 0) {
  const [rev, setRev] = useState(0);
  const [state, set] = useState<{ url: string; data?: T; error?: RequestError }>();
  useEffect(() => {
    if (!url) return;
    const controller = new AbortController();
    request<T>(url, undefined, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) set({ url, data });
      })
      .catch((error) => {
        if (!controller.signal.aborted) set({ url, error });
      });
    return () => controller.abort();
  }, [url, rev, version]);
  return {
    ...(state?.url === url ? state : {}),
    retry: () => {
      set(undefined);
      setRev((r) => r + 1);
    },
  };
}
