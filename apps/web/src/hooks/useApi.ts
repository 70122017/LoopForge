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
  project_name: string;
  task_name: string;
  artifact_type: "prompt" | "skill";
  optimization_goal: string;
  prompt_content: string;
  test_cases: OptimizationTestCase[];
  max_rounds: number;
  max_candidates_per_round: number;
  max_tokens?: number;
  adapter_type: string;
  llm: LLMInput;
  test_llm: LLMInput;
}

export interface RunOptimizationResponse {
  run_id: number;
  project_id: number;
  task_id: number;
  test_case_count: number;
  status: string;
}

export interface OptimizationReport {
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
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    throw new Error(res.status + ": " + (await res.text()).slice(0, 200));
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
    fetchJSON<OptimizationReport>(API_BASE + "/runs/" + runId + "/report"),

  // Complete task + artifact + dataset + run workflow
  runOptimization: (data: RunOptimizationInput) =>
    fetchJSON<RunOptimizationResponse>(API_BASE + "/optimization/run", {
      method: "POST",
      body: JSON.stringify(data),
    }),
};
