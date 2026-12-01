"""LLM Judge for semantic evaluation of answers.

The Judge can reuse the configured optimization model to evaluate answer quality
when exact matching is insufficient.
"""

from dataclasses import dataclass, field
from typing import Mapping, Optional

from packages.evaluation.metrics import MetricDirection


@dataclass
class JudgeVerdict:
    """Result from the LLM judge."""

    score: float  # 0.0 - 1.0
    is_correct: bool
    reasoning: str
    errors: list[str] = field(default_factory=list)


class Judge:
    """LLM-based answer evaluator.

    Reuses the configured optimization model. In production, this calls
    the configured LLM API with a judge-specific system prompt.
    """

    JUDGE_SYSTEM_PROMPT = """You are an evaluation judge for an AI optimization platform.
Your task is to evaluate whether an AI's answer correctly addresses the user's question.

Scoring guidelines:
- 1.0: Perfect answer, completely correct and well-formatted
- 0.8: Mostly correct, minor issues
- 0.5: Partially correct, significant issues
- 0.2: Mostly incorrect
- 0.0: Completely wrong or irrelevant

Return your evaluation as JSON with these fields:
- score: float (0.0-1.0)
- is_correct: boolean
- reasoning: string (brief explanation)
- errors: list of strings (specific issues found)"""

    def __init__(self, model_provider: str = "openai", model_name: str = "gpt-4o"):
        self.model_provider = model_provider
        self.model_name = model_name

    async def evaluate(
        self,
        question: str,
        answer: str,
        expected_answer: str,
        criteria: Optional[dict] = None,
    ) -> JudgeVerdict:
        """Evaluate an answer using the LLM judge.

        In MVP, this calls the optimization model. The implementation below is a
        stub that will be replaced with actual LLM API calls.
        """
        # Placeholder: in production, call the LLM API
        _user_prompt = self._build_prompt(question, answer, expected_answer, criteria)

        # TODO: Call LLM API with JUDGE_SYSTEM_PROMPT + user_prompt
        # For now, return a simple heuristic-based verdict
        return self._heuristic_evaluate(question, answer, expected_answer)

    def _build_prompt(
        self,
        question: str,
        answer: str,
        expected: str,
        criteria: Optional[dict],
    ) -> str:
        prompt = f"""Question: {question}

AI's Answer: {answer}

Expected Answer: {expected}"""
        if criteria:
            prompt += "\n\nAdditional Criteria: " + str(criteria)
        return prompt

    def _heuristic_evaluate(
        self,
        question: str,
        answer: str,
        expected: str,
    ) -> JudgeVerdict:
        """Simple heuristic evaluation for MVP testing."""
        a = answer.strip().lower() if answer else ""
        e = expected.strip().lower() if expected else ""

        if not a:
            return JudgeVerdict(score=0.0, is_correct=False, reasoning="Empty answer", errors=["empty_answer"])

        if a == e:
            return JudgeVerdict(score=1.0, is_correct=True, reasoning="Exact match", errors=[])

        if e in a:
            return JudgeVerdict(score=0.8, is_correct=True, reasoning="Expected answer contained in response", errors=[])

        # Check for keyword overlap
        e_words = set(e.split())
        a_words = set(a.split())
        overlap = len(e_words & a_words)
        if overlap > 0:
            ratio = overlap / max(len(e_words), 1)
            return JudgeVerdict(
                score=min(0.7, ratio),
                is_correct=ratio > 0.5,
                reasoning=f"Partial match: {overlap}/{len(e_words)} keywords overlap",
                errors=["partial_match"],
            )

        return JudgeVerdict(score=0.0, is_correct=False, reasoning="No match", errors=["no_match"])


class RegressionChecker:
    """Verifies that new candidates don't degrade baseline capabilities."""

    @staticmethod
    def check_regression(
        baseline_scores: dict[int, dict[str, float]],  # case_id -> metric scores
        candidate_scores: dict[int, dict[str, float]],
        regression_threshold: float = 0.95,
        metric_directions: Optional[Mapping[str, MetricDirection | str]] = None,
        metric_tolerances: Optional[Mapping[str, float]] = None,
        absolute_tolerances: Optional[Mapping[str, float]] = None,
    ) -> tuple[bool, list[str]]:
        """Compare raw per-case metrics using their declared direction.

        ``regression_threshold`` is retained for compatibility. A value of
        ``0.95`` means a default 5% relative degradation tolerance. Per-metric
        tolerances override it. Higher-is-better metrics may not fall below
        ``baseline * (1 - tolerance)``; lower-is-better metrics may not rise
        above ``baseline * (1 + tolerance)``.

        Returns (passed, violation_details).
        """
        if not 0 <= regression_threshold <= 1:
            raise ValueError("regression_threshold must be between 0 and 1")

        directions = metric_directions or {}
        tolerances = metric_tolerances or {}
        absolute = absolute_tolerances or {}
        default_tolerance = 1.0 - regression_threshold
        violations: list[str] = []

        for case_id, baseline in baseline_scores.items():
            if case_id not in candidate_scores:
                violations.append(f"Case {case_id}: missing candidate scores")
                continue
            candidate = candidate_scores[case_id]

            for metric, base_score in baseline.items():
                if metric not in candidate:
                    violations.append(f"Case {case_id}, metric '{metric}': missing candidate score")
                    continue

                cand_score = candidate[metric]
                direction_value = directions.get(metric, MetricDirection.HIGHER_BETTER)
                try:
                    direction = (
                        direction_value
                        if isinstance(direction_value, MetricDirection)
                        else MetricDirection(getattr(direction_value, "value", direction_value))
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Unknown direction for metric '{metric}': {direction_value}"
                    ) from exc

                tolerance = float(tolerances.get(metric, default_tolerance))
                absolute_tolerance = float(absolute.get(metric, 0.0))
                if tolerance < 0 or absolute_tolerance < 0:
                    raise ValueError("Regression tolerances must be non-negative")

                if direction == MetricDirection.HIGHER_BETTER:
                    limit = base_score * (1.0 - tolerance) - absolute_tolerance
                    regressed = cand_score < limit
                    comparison = "minimum"
                else:
                    limit = base_score * (1.0 + tolerance) + absolute_tolerance
                    regressed = cand_score > limit
                    comparison = "maximum"

                if regressed:
                    violations.append(
                        f"Case {case_id}, metric '{metric}': "
                        f"baseline={base_score:.3f}, candidate={cand_score:.3f}, "
                        f"allowed {comparison}={limit:.3f}, "
                        f"direction={direction.value}"
                    )

        return len(violations) == 0, violations
