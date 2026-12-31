"""Project scored workbench development executions into the research editor protocol."""

from dataclasses import replace

from packages.evaluation.business_risk import Risk, development_risks
from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.evidence import development_errors
from packages.evaluation.iteration import (
    DevelopmentHistory,
    annotate_feedback,
    full_batch_progress,
)
from packages.evaluation.iteration_grading import load_grader
from packages.evaluation.skill_bundle import parse
from packages.optimizers.iteration_search import development_text


class SiteFeedback:
    """Keep ordinary parent observations separate from proposals and slow-update pairs."""

    def __init__(self, run, train, seed, *, skillopt=False):
        config = run.run_config["business_iteration"]
        self.ids = {c.id: config["case_ids"][str(c.id)] for c in train}
        if len(set(self.ids.values())) != len(train):
            raise ValueError("开发题编号重复")
        self.run_id = run.id
        self.goal = run.task.optimization_goal
        grader = load_grader(run.run_config["grader"])
        if grader.kind != config["grader"]:
            raise ValueError("开发反馈与工作台评分方式不一致")
        self.grader = grader.kind
        self.skillopt_grader = grader if skillopt else None
        self.grader_sha = fingerprint(grader.model_dump())
        self.critical = config["critical_fields"]
        self.rules = [Risk.model_validate(r) for r in config.get("risk_rules", [])]
        self.history = (
            DevelopmentHistory(fingerprint(seed), self.ids.values(), self.critical)
            if skillopt
            else None
        )
        self.scores = {}
        self.parents = []
        self.first_entry = None
        self.evidence = {}

    def admit(self, step, content):
        if self.first_entry is None:
            self.first_entry = (step, fingerprint(content))

    def rows(self, content, cases, executions, scored, *, batch=None):
        """Use the recorded grade and answer together. Only parents have a batch index."""
        body = fingerprint(content)
        facts, panel = {}, {}
        for case, execution, score in zip(cases, executions, scored, strict=True):
            grade = score.accuracy_observation
            key = TrialKey(
                str(self.run_id), "development", str(case.id), 1, str(score.candidate_id)
            )
            if (
                case.id not in self.ids
                or execution.run_id != self.run_id
                or execution.test_case_id != case.id
                or (score.execution_id, score.test_case_id) != (execution.id, case.id)
                or execution.is_error
                or not isinstance(execution.answer, str)
                or grade is None
                or grade.status != "scored"
                or grade.key != key
                or grade.contract
                != fingerprint([self.run_id, execution.id, case.id, score.candidate_id])
                or grade.answer_sha != fingerprint(case.expected_answer)
                or grade.grader_sha != self.grader_sha
                or type(grade.passed) is not bool
                or grade.passed != score.scores["accuracy"]
            ):
                raise ValueError("开发反馈必须来自对应开发题的完整评分")
            uid = self.ids[case.id]
            key = replace(grade.key, case=uid, candidate=body)
            panel[uid, key.repeat] = replace(grade, key=key)
            expected = parse(case.expected_answer) if self.grader == "rules" else None
            facts[uid] = {
                "question": case.question,
                **development_text(
                    case.expected_answer,
                    execution.answer,
                    skillopt_grader=self.skillopt_grader,
                ),
                "passed": grade.passed,
                "reason": grade.reason,
                "errors": development_errors(grade, self.grader, expected),
                "correct_fields": sorted(grade.correct),
            }
            if self.rules:
                facts[uid]["business_risks"] = development_risks(
                    self.rules, grade, case.expected_answer, execution.answer
                )
        if not facts or len(facts) != len(cases):
            raise ValueError("开发反馈的批次为空或题目重复")
        if self.history is None:
            if len(panel) != len(self.ids):
                raise ValueError("GEPA 开发反馈需要完整的开发分区")
            self.scores[body] = panel
        if batch is not None:
            if self.history is not None:
                self.history.observe(batch, panel)
                progress = self.history.progress(body, self.first_entry, batch=batch)
            else:
                progress = full_batch_progress(
                    self.scores,
                    self.parents,
                    panel,
                    self.critical,
                    self.first_entry,
                    len(self.parents),
                )
                self.parents.append(body)
            self.evidence[batch] = annotate_feedback(self.goal, facts, progress)
        return {case.id: facts[self.ids[case.id]] for case in cases}
