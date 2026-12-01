"""Optimization report generation (D56 — core MVP output)."""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ReportData:
    """Aggregated data for the optimization report."""

    run_id: int
    task_name: str
    artifact_type: str
    optimization_goal: Optional[str]

    # Baseline
    baseline_version: str = ""
    baseline_score: float = 0.0

    # Recommended
    recommended_version: str = ""
    recommended_score: float = 0.0
    improvement: float = 0.0

    # Iteration details
    total_rounds: int = 0
    total_candidates: int = 0
    pareto_candidates: int = 0

    # Metric trends
    metric_trends: list[dict] = field(default_factory=list)

    # Resource consumption
    total_tokens: int = 0
    total_time_seconds: float = 0.0

    # Candidate comparison
    candidate_comparison: list[dict] = field(default_factory=list)

    # Stop reason
    stop_reason: str = ""
    stop_reason_detail: str = ""


class ReportGenerator:
    """Generates structured optimization reports for human review.

    The report is the MVP's core output (D56): it explains what was
    optimized, why, how much it improved, and the evidence behind it.
    """

    def generate(self, data: ReportData) -> dict:
        """Generate a complete report dict from aggregated data."""
        return {
            "summary": self._build_summary(data),
            "baseline": self._build_baseline_section(data),
            "recommendation": self._build_recommendation(data),
            "iterations": self._build_iteration_section(data),
            "candidates": data.candidate_comparison,
            "resources": {
                "total_tokens": data.total_tokens,
                "total_time_seconds": data.total_time_seconds,
            },
            "stop_reason": {
                "code": data.stop_reason,
                "detail": data.stop_reason_detail,
            },
        }

    def _build_summary(self, data: ReportData) -> dict:
        return {
            "task": data.task_name,
            "type": data.artifact_type,
            "goal": data.optimization_goal,
            "rounds_executed": data.total_rounds,
            "candidates_generated": data.total_candidates,
            "baseline_score": data.baseline_score,
            "recommended_score": data.recommended_score,
            "improvement": data.improvement,
            "verdict": "recommended" if data.improvement > 0 else "no_improvement",
        }

    def _build_baseline_section(self, data: ReportData) -> dict:
        return {
            "version": data.baseline_version,
            "composite_score": data.baseline_score,
        }

    def _build_recommendation(self, data: ReportData) -> dict:
        return {
            "version": data.recommended_version,
            "composite_score": data.recommended_score,
            "improvement_vs_baseline": data.improvement,
            "pareto_optimal": True,
        }

    def _build_iteration_section(self, data: ReportData) -> list[dict]:
        return data.metric_trends
