import {sessionHeaders} from "./session";
import { useState, useCallback } from "react";

const API_BASE = "/api";

export interface Project {
  id: number;
  name: string;
  adapter_type: string;
  created_at: string;
}

export interface Task {
  id: number;
  project_id: number;
  name: string;
  artifact_type: "prompt" | "skill";
  status: string;
  created_at: string;
}

export interface RunInfo {
  id: number;
  source_run_id?: number | null;
  max_micro_cny?: number | null;
  amount?: { sent: number; spent_micro_cny: number; pending_micro_cny: number } | null;
  task_id: number;
  run_label: string;
  phase: string;
  current_round: number;
  max_rounds: number;
  tokens_consumed: number;
  elapsed_seconds: number;
  stop_reason: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export type RunMode = "evaluate" | "compare" | "optimize";
export type GraderKind = "exact" | "json" | "numeric" | "rules" | "judge" | "tool";
export interface RecentRun {
  created_at?:string;
  run_mode: RunMode;
  id: number;
  task_name: string | null;
  run_label: string;
  phase: string;
  has_report: boolean;
  has_candidates: boolean;
}

export type Outcome = "fixed" | "regressed" | "kept" | "failed" | "missing";
export type Observation = {
  passed: boolean | null;
  answer?: unknown;
  reason: string;
  scores?: Record<string, number>;
  checks?: Record<string, boolean>;
};
type Metrics = {
  paired_correct: number;
  input_tokens: number | null;
  output_tokens: number | null;
  p50_ms: number | null;
  p95_ms: number | null;
  flip_rate: number | null;
  cost_cny: number | null;
};
export interface BaselineReview {
  note: string;
  run_id: number;
  rows: { id: string; title: string; expected: unknown; split: string; baseline: Observation }[];
}
export interface Comparison {
  can_rescore?: boolean;
  rescored?: boolean;
  source: string;
  run_id?: number;
  candidate_id?: number;
  kind?: string;
  title?: string;
  model?: string;
  repeats?: number;
  sha256?: string;
  baseline: string;
  candidate: string;
  note: string;
  verdict?: string;
  reasons?: string[];
  splits: Record<string, Record<Outcome, number> & {
    paired: number;
    planned: number;
    cases?: number;
    families?: number;
    fixed_families?: number;
    net_pp: number | null;
    baseline: Metrics;
    candidate: Metrics;
  }>;
  rows: {
    id: string;
    title: string;
    expected: unknown;
    repeat: number;
    split: string;
    outcome: Outcome;
    baseline: Observation;
    candidate: Observation;
  }[];
}

export interface Candidate {
  id: number;
  round_number: number;
  mutation_strategy: string;
  is_pareto_optimal: boolean;
  composite_score: number | null;
  status: string;
  passed_constraints: boolean;
  regression_passed: boolean | null;
  version_label: string | null;
  content: string | null;
  change_summary: string | null;
  latency_avg_ms: number | null;
  latency_max_ms: number | null;
  latency_min_ms: number | null;
  execution_count: number;
}

export interface OptimizationTestCase {
  partition?: "train" | "validation" | "locked_test";
  family_id?: string;
  baseline_answer?: string;
  candidate_answer?: string;
  question: string;
  expected_answer: string;
}

export interface LLMInput {
  provider: string;
  model_name: string;
  api_base: string;
  api_key?: string;
}

export interface RunOptimizationInput {
  run_mode: RunMode;
  candidate_content?: string;
  grader: { kind: GraderKind; abs_tol?: number; rel_tol?: number };
  project_name: string;
  task_name: string;
  artifact_type: "prompt" | "skill";
  optimization_goal: string;
  prompt_content: string;
  test_cases: OptimizationTestCase[];
  max_rounds?: number;
  max_candidates_per_round: number;
  optimizer?: {
    engine: "legacy" | "gepa" | "skillopt"; selection?: "pareto" | "current_best";
    protected_text?: string[];
    defer_locked?: boolean; max_target_calls?: number; max_optimizer_calls?: number;
    acceptance_budget?: {max_target_calls: number; max_tokens: number; max_seconds: number};
  };
  optimizer_seed?: number;
  max_seconds?: number;
  max_tokens?: number;
  adapter_type: string;
  llm?: LLMInput;
  test_llm?: LLMInput;
}

export interface RunOptimizationResponse {
  run_id: number;
  project_id: number;
  task_id: number;
  test_case_count: number;
  status: string;
}

interface DemoArm {
  target_calls: number;
  reflection_calls: number;
  reflection_input_chars: number;
  reflection_input_units: number;
  rounds: {
    pairs: {failure_position: number; success_position: number | null}[];
    validation_fixed: number;
    validation_regressed: number;
    regression_passed: boolean;
  }[];
}

export interface ReflectionDemoResult {
  gepa: string;
  external_requests: number;
  example: {failure: string; success: string};
  scripted_rewrites: string[];
  standard: DemoArm;
  contrastive: DemoArm;
}

export interface ReceiptUsage {
  calls: number;
  tokens: number;
  micro_cny: number;
  ms: number;
}

export interface OptimizationReport {
  can_review_iteration?: boolean;
  original_content?: string | null;
  receipt_audit?: {
    costs: Record<"site" | "once" | "extra" | "failed", ReceiptUsage>;
    first_correct: number;
    vs_first: { fixed: number; regressed: number };
    fixed: number;
    regressed: number;
    lost_checks: Record<string, string[]>;
  };
  id: number;
  run_id: number;
  recommended_candidate_id: number | null;
  recommended_version_label: string | null;
  recommended_content: string | null;
  summary: string | Record<string, unknown> | null;
  metric_trends: Record<string, unknown> | unknown[] | null;
  candidate_comparison: Record<string, unknown> | unknown[] | null;
  resource_consumption: Record<string, unknown> | null;
  stop_reason_detail: string | null;
}

async function fetchJSON<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...sessionHeaders() },
    ...options,
  });
  if(res.status===401)window.dispatchEvent(new Event("lf-expired"));
  if (!res.ok) {
    const body = await res.text();
    let detail;
    try { detail = JSON.parse(body).detail; } catch {}
    if (Array.isArray(detail) && detail[0]?.msg) {
      throw new Error(detail[0].loc?.slice(1).join(" · ") + " · " + detail[0].msg);
    }
    throw new Error(typeof detail === "string" ? detail : res.status + " · 请求失败");
  }
  const payload = await res.json();
  if (
    payload
    && typeof payload === "object"
    && "error" in payload
    && typeof payload.error === "string"
  ) {
    throw new Error(payload.error);
  }
  return payload as T;
}

export function useApi() {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const call = useCallback(async <T>(fn: () => Promise<T>): Promise<T | null> => {
    setLoading(true);
    setError(null);
    try {
      const result = await fn();
      return result;
    } catch (e: unknown) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      return null;
    } finally {
      setLoading(false);
    }
  }, []);

  return { loading, error, call };
}

export const api = {
  reflectionDemo: () =>
    fetchJSON<ReflectionDemoResult>(API_BASE + "/optimization/reflection-demo", {method: "POST"}),
  // Projects
  listProjects: () => fetchJSON<Project[]>(API_BASE + "/projects"),
  getProject: (id: number) => fetchJSON<Project>(API_BASE + "/projects/" + id),
  createProject: (data: { name: string; description?: string; adapter_type?: string }) =>
    fetchJSON<Project>(API_BASE + "/projects", {
      method: "POST",
      body: JSON.stringify(data),
    }),

  // Tasks
  listTasks: (projectId?: number) =>
    fetchJSON<Task[]>(API_BASE + "/tasks" + (projectId ? "?project_id=" + projectId : "")),
  getTask: (id: number) => fetchJSON<Task>(API_BASE + "/tasks/" + id),
  createTask: (data: { project_id: number; name: string; artifact_type: string; optimization_goal?: string }) =>
    fetchJSON<Task>(API_BASE + "/tasks", {
      method: "POST",
      body: JSON.stringify(data),
    }),

  // Runs
  listRuns: () => fetchJSON<RecentRun[]>(API_BASE + "/runs"),
  baseline: (run: number) => fetchJSON<BaselineReview>(API_BASE + "/runs/" + run + "/baseline-review"),
  compare: (run: number, candidate: number, rescore = false) =>
    fetchJSON<Comparison>(API_BASE + "/runs/" + run + "/candidates/" + candidate + "/review" + (rescore ? "?rescore_json=true" : "")),
  archive: () => fetchJSON<Comparison[]>(API_BASE + "/evaluations"),
  check: (file: File) => fetchJSON<Comparison>(API_BASE + "/evaluations/review", {method: "POST", body: file}),
  createRun: (taskId: number, data: {
    run_label: string;
    max_rounds?: number;
    max_tokens?: number;
    max_seconds?: number;
    split_seed?: number;
    optimizer_seed?: number;
    target_seed?: number;
  }) =>
    fetchJSON<RunInfo>(API_BASE + "/runs/" + taskId + "/runs", {
      method: "POST",
      body: JSON.stringify(data),
    }),
  startRun: (runId: number) =>
    fetchJSON<{ status: string }>(API_BASE + "/runs/" + runId + "/start", { method: "POST" }),
  pauseRun: (runId: number) =>
    fetchJSON<{ status: string }>(API_BASE + "/runs/" + runId + "/pause", { method: "POST" }),
  resumeRun: (runId: number) =>
    fetchJSON<{ status: string }>(API_BASE + "/runs/" + runId + "/resume", { method: "POST" }),
  getRun: (id: number) => fetchJSON<RunInfo>(API_BASE + "/runs/" + id),
  listCandidates: (runId: number) =>
    fetchJSON<Candidate[]>(API_BASE + "/runs/" + runId + "/candidates"),
  getReport: (runId: number) =>
    fetchJSON<OptimizationReport>(API_BASE + "/runs/" + runId + "/report?include_delivery=true"),

  // Complete task + artifact + dataset + run workflow
  runOptimization: async (data: RunOptimizationInput) => {
    if (data.optimizer) {
      const supported = await fetchJSON<{selection?: string[]; explicit_family_v1?: boolean;
        single_partitioned_run?: boolean; skill_body_only?: boolean;
        skillopt?: string; skillopt_review_v1?: boolean; skillopt_official_defaults?: boolean; skillopt_error?: string; gepa_error?: string}>(API_BASE + "/optimization/optimizers");
      if (data.optimizer.engine === "skillopt" && (supported.skillopt !== "0.2.0" || !supported.skillopt_review_v1 || !supported.skillopt_official_defaults)) {
        throw new Error(supported.skillopt_error || "后端尚未支持 SkillOpt 官方默认训练配置，请先重启新版后端。");
      }
      if (data.optimizer.engine === "skillopt" && data.artifact_type === "skill" && !supported.skill_body_only) {
        throw new Error("后端尚未支持保留 Skill 文件头，请先重启新版后端。");
      }
      if (!data.optimizer.defer_locked && data.test_cases.some(c => c.partition) && !supported.single_partitioned_run) {
        throw new Error("后端尚未支持分区题单单独验收，请先重启新版后端。");
      }
      if (data.optimizer.acceptance_budget && !supported.explicit_family_v1) {
        throw new Error("后端不支持分区题单或缺少对照依赖，已停止提交。");
      }
      if (data.optimizer.selection && !supported.selection?.includes(data.optimizer.selection)) {
        throw new Error(supported.gepa_error || "后端尚未支持所选 GEPA 策略，已停止提交。");
      }
    }
    return fetchJSON<RunOptimizationResponse>(API_BASE + "/optimization/run", {
      method: "POST",
      body: JSON.stringify(data),
    });
  },
};
