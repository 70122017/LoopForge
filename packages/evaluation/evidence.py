"""Local scoring boundary. Only the explicitly projected development tuple is for reflection."""

from copy import deepcopy
from dataclasses import asdict, dataclass, replace

from .business_risk import development_risks
from .comparison import Case, EvaluationResult, Plan, TrialKey, fingerprint, review
from .skill_bundle import Bundle, encode
from .splits import explicit_split


@dataclass(frozen=True)
class Binding:
    case: Case
    db_id: int

    @property
    def family_id(self):
        return self.case.family

    @property
    def partition(self):
        return "train" if self.case.partition == "development" else self.case.partition


def database_values(item):
    return encode({"id": item.id, "prompt": item.prompt, "input": item.input}), encode(
        item.expected
    )


def freeze_cases(bundle: Bundle, records, partitions=None) -> tuple[Binding, ...]:
    """Join by external key, check stored payloads, then reuse the legacy split validator."""
    if records.keys() != bundle.items.keys() or (
        partitions is not None and partitions.keys() != bundle.items.keys()
    ):
        raise ValueError("incomplete case mapping")
    bindings = []
    for case in bundle.plan("imported").cases:
        item = bundle.items[case.case]
        db = records[case.case]
        if (
            type(db.id) is not int
            or db.id <= 0
            or database_values(item) != (db.question, db.expected_answer)
        ):
            raise ValueError("case binding mismatch")
        if partitions is not None:
            partition = partitions[case.case]
            if partition == "train":
                partition = "development"
            if partition not in {"development", "validation", "locked_test"}:
                raise ValueError("unknown partition")
            if case.family.strip().casefold() in {"manual", "unknown"}:
                raise ValueError("source family required for optimization")
            case = replace(case, partition=partition)
        bindings.append(Binding(case, db.id))
    if len({b.db_id for b in bindings}) != len(bindings):
        raise ValueError("duplicate database id")
    if partitions is not None:
        explicit_split([records[b.case.case] for b in bindings], bindings, seed=0)
    return tuple(bindings)


def partition_plan(base: Plan, bindings: tuple[Binding, ...], partition: str) -> Plan:
    """Expose one partition only. The locked set has no optimization plan."""
    if partition not in {"execution", "development", "validation"}:
        raise ValueError("not an evaluation or optimization batch")
    if tuple(replace(b.case, partition="execution") for b in bindings) != base.cases:
        raise ValueError("plan and binding mismatch")
    return replace(
        base,
        cases=tuple(b.case for b in bindings if b.case.partition == partition),
        context={**base.context, "binding_sha": fingerprint([asdict(b) for b in bindings])},
    )


@dataclass(frozen=True)
class Receipt:
    key: TrialKey
    contract: str
    db_id: int
    answer: str | None
    failed: bool = False
    trace: str | None = None


def development_errors(row, grader, expected):
    """Describe only the checks that failed, with the original rule where applicable."""
    errors = []
    for field, status in row.fields.items():
        if status == "correct":
            continue
        issue = {"field": field, "status": status}
        if grader == "rules":
            rule, index = field[:-1].split("[")
            target = expected[rule]
            issue["condition"] = target[int(index)] if isinstance(target, list) else target
        errors.append(issue)
    errors.extend({"field": k, "status": "extra"} for k in row.extra)
    if not row.passed and not errors:
        errors.append({"field": "$", "status": row.reason or "wrong_value"})
    return errors


def _development(bundle, row, answer, risk_rules):
    item = bundle.items[row.key.case]
    fact = {
        "prompt": item.prompt,
        "input": deepcopy(item.input),
        "correct_fields": sorted(row.correct),
        "key": asdict(row.key),
        "passed": row.passed,
        "reason": row.reason,
        "actual": answer,
        "expected": deepcopy(item.expected),
        "errors": development_errors(row, bundle.config.grader, item.expected),
        "grader": bundle.grader.model_dump() if bundle.grader else {"kind": bundle.config.grader},
    }
    if risk_rules:
        fact["business_risks"] = development_risks(risk_rules, row, bundle.reference(item), answer)
    return fact


@dataclass(frozen=True)
class Projection:
    development: tuple[dict, ...] = ()
    selection_scores: tuple[float, ...] = ()


def development_batch(plan, ids):
    """Freeze the sampler's requested subset before looking at any responses."""
    cases = {c.case: c for c in plan.cases}
    if (
        any(c.partition != "development" for c in plan.cases)
        or not ids
        or len(set(ids)) != len(ids)
        or not set(ids) <= cases.keys()
    ):
        raise ValueError("invalid development sample")
    return replace(plan, cases=tuple(cases[i] for i in ids))


def score_batch(bundle, plan, bindings, receipts, *, development_ids=None, risk_rules=()):
    """Return a local review and two separate destinations, in plan order, never partial feedback."""
    partition = plan.cases[0].partition
    base = bundle.plan("imported")
    frozen = partition_plan(base, bindings, partition)
    if development_ids is not None:
        frozen = development_batch(frozen, development_ids)
    if (
        plan.cases != frozen.cases
        or plan.context.get("binding_sha") != frozen.context["binding_sha"]
    ):
        raise ValueError("batch no longer matches frozen cases")
    if plan.context != frozen.context or plan.repeats != frozen.repeats:
        raise ValueError("execution conditions changed")
    expected = dict(plan.expected())
    ids = {b.case.case: b.db_id for b in bindings}
    rows, answers = [], {}
    for r in receipts:
        meta = {"trace": r.trace}
        if (
            r.key not in expected
            or expected[r.key] != r.contract
            or type(r.db_id) is not int
            or ids.get(r.key.case) != r.db_id
        ):
            result = EvaluationResult(r.key, r.contract, None, status="mismatch", **meta)
        elif r.failed or not isinstance(r.answer, str):
            status = "failed" if r.failed else "missing_evidence"
            reason = "request_failed" if r.failed else "no_answer"
            result = EvaluationResult(r.key, r.contract, None, status=status, reason=reason, **meta)
        else:
            try:
                result = bundle.score(r.key, r.contract, r.answer, **meta)
            except (ValueError, TypeError, ArithmeticError, RecursionError):
                result = EvaluationResult(
                    r.key, r.contract, None, status="failed", reason="grading_error", **meta
                )
            answers[r.key] = r.answer
        rows.append(result)
    checked = review(plan, rows)
    if checked.issues or partition == "execution":
        return checked, Projection()
    if partition == "validation":
        return checked, Projection(
            selection_scores=tuple(float(checked.valid[k].passed) for k in expected)
        )
    return checked, Projection(
        development=tuple(
            _development(bundle, checked.valid[k], answers[k], risk_rules) for k in expected
        )
    )
