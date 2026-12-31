"""Case-local explanations for the two existing synthetic business graders."""

from packages.benchmark import epoch_coverage
from packages.benchmark.materials import canonical
from packages.evaluation.graders import Grader

READERS = {"course": epoch_coverage.course, "print": epoch_coverage.printing}
GRADER = Grader(kind="json")


def development_basis(name, cases):
    """Bind the task's train split only. Reject ambiguous or inconsistent references."""
    read = READERS[name]
    evidence = {}
    for case in cases.values():
        if case["partition"] != "train":
            continue
        question, expected = case["question"], case["expected_answer"]
        reasons = {}
        _, ref, _ = read(question, reasons=reasons)
        if (
            question in evidence
            or not GRADER.grade(canonical(ref), expected)[0]
            or ref.keys() != reasons.keys()
        ):
            raise ValueError("开发题重复或判分依据与冻结答案不符")
        evidence[question] = (expected, ref, reasons)

    def explain(question, expected, wrong):
        if question not in evidence or evidence[question][0] != expected:
            raise ValueError("判分依据仅用于绑定的开发题及其原始参考答案")
        _, ref, reasons = evidence[question]
        fields = [key for key in wrong if key in ref]
        if not fields:
            return None
        facts = "；".join(dict.fromkeys(item for k in fields for item in reasons[k]))
        return f"判分依据：{facts}。对应错项应为{canonical({k: ref[k] for k in fields})}"

    return explain
