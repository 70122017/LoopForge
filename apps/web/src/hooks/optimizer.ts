import type { RunOptimizationInput } from "./useApi";

export type OptimizerChoice = "auto" | "legacy" | "pareto" | "current_best" | "skillopt";
type Limits = { max_target_calls: number; max_optimizer_calls: number };

// Same minibatch and validation accounting as official_gepa.search on the site.
// This is a capacity estimate, not a prediction of how many drafts will pass.
export function gepaTargets(training: number, validation: number, locked: number, rounds: number) {
  const batch = 2 * Math.min(3, training) + validation;
  return { minimum: validation + batch + 2 * locked, full: validation + rounds * batch + 2 * locked };
}

// Research cohorts are submitted separately. A partition manifest determines
// the inputs, never the number of searches or the release protocol.
export function singleOptimizer(
  choice: Exclude<OptimizerChoice, "auto">,
  limits: Limits | undefined,
  protectedLines: string[],
): RunOptimizationInput["optimizer"] {
  if (choice === "skillopt") {
    return { engine: "skillopt", protected_text: protectedLines.length ? protectedLines : undefined };
  }
  if (choice === "legacy" && !limits) return undefined;
  return choice === "legacy"
    ? { engine: "legacy", ...limits }
    : { engine: "gepa", selection: choice, ...limits };
}
