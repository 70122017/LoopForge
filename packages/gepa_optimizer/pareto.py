"""Pareto-frontier selection for multi-objective optimization."""

from dataclasses import dataclass, field


@dataclass
class CandidateScore:
    """Multi-dimensional score for a single candidate."""

    candidate_id: int
    scores: dict[str, float]  # metric_name -> normalized score
    composite_score: float = 0.0
    passed_constraints: bool = True
    constraint_violations: list[str] = field(default_factory=list)


class ParetoSelector:
    """Selects non-dominated candidates using Pareto dominance.

    A candidate A dominates B if A is at least as good as B in all metrics
    and strictly better in at least one metric.
    """

    def select_pareto_front(
        self,
        candidates: list[CandidateScore],
        metric_directions: dict[str, str],  # "higher_better" or "lower_better"
    ) -> list[CandidateScore]:
        """Return the Pareto-optimal subset of candidates."""

        # Filter by hard constraints first
        valid = [c for c in candidates if c.passed_constraints]

        # Find non-dominated candidates
        pareto_front: list[CandidateScore] = []
        for c in valid:
            dominated = False
            for other in valid:
                if c.candidate_id == other.candidate_id:
                    continue
                if self._dominates(other, c, metric_directions):
                    dominated = True
                    break
            if not dominated:
                pareto_front.append(c)

        return pareto_front

    def _dominates(
        self,
        a: CandidateScore,
        b: CandidateScore,
        directions: dict[str, str],
    ) -> bool:
        """Check if candidate A dominates candidate B."""
        at_least_as_good = True
        strictly_better = False

        for metric, a_score in a.scores.items():
            b_score = b.scores.get(metric, 0.0)
            direction = directions.get(metric, "higher_better")

            if direction == "higher_better":
                if a_score < b_score:
                    at_least_as_good = False
                    break
                if a_score > b_score:
                    strictly_better = True
            else:  # lower_better
                if a_score > b_score:
                    at_least_as_good = False
                    break
                if a_score < b_score:
                    strictly_better = True

        return at_least_as_good and strictly_better

    def compute_composite_score(
        self,
        candidate: CandidateScore,
        weights: dict[str, float],
    ) -> float:
        """Compute weighted composite score."""
        total = 0.0
        for metric, weight in weights.items():
            score = candidate.scores.get(metric, 0.0)
            total += score * weight
        candidate.composite_score = total
        return total
