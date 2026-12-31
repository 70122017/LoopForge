"""G05a-5. Reproduce a historical edit using D only. No provider or private splits."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

from packages.benchmark import g05_live as base
from packages.benchmark import g05_memory as previous
from packages.benchmark import g05_rules as public
from packages.benchmark.materials import canonical, digest
from packages.optimizers.instruction_ablation import AblationEvolution
from packages.optimizers.instruction_evolution import Version, compare, grade
from packages.optimizers.instruction_minimal import Clause, DecisionList, propose

# Surface grammar only. No target rule, reference instruction or example labels.
ACTIONS = {
    "close": "关闭",
    "risk": "交风控岗",
    "desk": "交受理台",
    "register": "交登记岗",
    "reconcile": "交清算岗",
}


def atom(key, value):
    return {"状态": "工单", "事项": "事项为", "入口": "入口为"}.get(key, key) + value


def parse_custody(region):
    terms = {atom(k, v): (k, v) for k, vs in base.VOCAB.facts.items() for v in vs}
    names = {label: k for k, label in ACTIONS.items()}
    clauses = []
    *rules, default, end = region.split("。")
    if end or not default.startswith("其余"):
        raise ValueError("missing fallback")
    for rule in rules:
        cond, action = rule.removeprefix("否则，").split("则")
        clauses.append(Clause(tuple(terms[t] for t in cond.split("且")), names[action]))
    return DecisionList(tuple(clauses), names[default[2:]])


def render_custody(rules):
    lines = [
        "且".join(atom(*t) for t in c.terms) + "则" + ACTIONS[c.action] + "。"
        for c in rules.clauses
    ]
    return "否则，".join(lines) + "其余" + ACTIONS[rules.default] + "。"


def parse_public(region):
    clauses = []
    while clause := public.CLAUSE.match(region):
        terms = tuple(tuple(s.split("=")) for s in clause[1].split("且"))
        clauses.append(Clause(terms, clause[2]))
        region = region[clause.end() :]
    fallback = public.FALLBACK.fullmatch(region)
    if not fallback:
        raise ValueError("invalid public grammar")
    return DecisionList(tuple(clauses), fallback[1])


def render_public(rules):
    return (
        "".join(
            "若" + "且".join(f"{k}={v}" for k, v in c.terms) + f"，则{c.action}。"
            for c in rules.clauses
        )
        + f"其余{rules.default}。"
    )


async def custody_input():
    # Reconstruct only the already accepted C1 and its eligible witness, using archived D.
    engine = previous.Continuation(None)
    original = await engine._evaluate(engine.task.editable)
    parent, _ = await engine._attempt("C1", original, original)
    _, packet = AblationEvolution._edit_request(engine, "E2", parent, None)
    return {
        "task": engine.task,
        "cases": engine.cases,
        "parent": parent,
        "field": "route",
        "vocabulary": base.VOCAB,
        "extract": base.extract,
        "groups": packet["groups"],
        "parse": parse_custody,
        "render": render_custody,
    }


def channel_check(rules, cases):
    # The fictional contract treats entry channel as immaterial. Diagnostic only.
    return {
        f"{c.ident}/{channel}": rules.decide({**row, "入口": channel}) == c.expected["route"]
        for c in cases
        for row in [json.loads(c.question)]
        for channel in base.VOCAB.facts["入口"]
        if channel != row["入口"]
    }


async def custody():
    inputs = await custody_input()
    parent = inputs["parent"]
    cases = inputs["cases"]
    plan = propose(**inputs)
    report = {
        "decision": plan,
        "observed_parent": parent.correct,
        "parent_text": parent.text,
        "candidate_text": None,
        "scope": "rule_projection_only",
    }
    if not plan["patch"]:
        return report
    child = plan["patch"]["replace"]
    # Freeze before running diagnostics. No changes to the patch in response to these scores.
    text = inputs["task"].render(child)
    report.update(candidate_text=text, candidate_hash=digest(text.encode()))
    before = channel_check(parse_custody(parent.region), cases)
    after = channel_check(parse_custody(child), cases)
    report["channel_variants"] = {
        "n": len(before),
        "parent": sum(before.values()),
        "candidate": sum(after.values()),
        "fixed": [i for i in before if after[i] and not before[i]],
        "lost": [i for i in before if before[i] and not after[i]],
    }
    # Remove each available control once, without changing the original proposal.
    excluded = set(plan["patch"]["evidence_ids"])
    controls = [
        c.ident for c in cases if c.ident not in excluded and parent.rows[c.ident]["passed"]
    ]
    report["control_order"] = controls
    report["without_control"] = {}
    for ident in controls:
        reduced = replace(parent, rows={k: v for k, v in parent.rows.items() if k != ident})
        smaller = inputs | {"cases": [c for c in cases if c.ident != ident], "parent": reduced}
        alternate = propose(**smaller)
        report["without_control"][ident] = {
            "reason": alternate["reason"],
            "survivors": alternate["survivors"],
            "same_edit": bool(alternate["patch"] and alternate["patch"]["replace"] == child),
            "alternatives": alternate.get("alternatives", []),
        }
    return report


# Controlled faults in two already-public fixtures. Keep the original, branch-missing
# versions as negative controls. These are *not* previous model-generated parents.
FAULTS = {
    "结算分流": "若状态=已撤销，则关闭。若类型=跨境且币种=本币，则外汇岗。若类型=退款且凭证=缺失，则补件。其余常规。",
    "资料发布": "若申请=撤回，则停止。若类别=通告，则发布。若类别=来稿且授权=未签且审校=通过，则发布。其余暂缓。",
}


async def public_check(fixture, region):
    task, space, cases, probes = public.material(fixture)
    field = fixture.field

    def run(block):
        rows = {}
        for c in cases:
            row = json.loads(c.question)
            answer = {field: public.decide(block, row), "count": row["count"]}
            rows[c.ident] = grade(canonical(answer), c.expected)
        return Version(block, task.render(block), rows)

    parent = run(region)
    plan = propose(
        task,
        cases,
        parent,
        field=field,
        vocabulary=space,
        extract=public.extract,
        parse=parse_public,
        render=render_public,
    )
    child = run(plan["patch"]["replace"]) if plan["patch"] else parent
    delta = compare(parent, child, task.critical)
    kept = child if delta["reason"] == "accepted" else parent
    frozen = {
        label: {"hash": v.key, "text": v.text} for label, v in (("parent", parent), ("kept", kept))
    }
    scored = await public.regress(task, frozen, probes, focus="kept")
    return {
        "carrier": fixture.carrier,
        "decision": plan,
        "parent": parent.text,
        "kept": kept.text,
        "development": [parent.correct, kept.correct, len(cases)],
        "delta": delta,
        "public_regression": [scored["correct"]["parent"], scored["correct"]["kept"], len(probes)],
        "regression_changes": scored["comparisons"]["kept-parent"],
    }


async def offline():
    result = {
        "trial": "g05a-minimal-01",
        "external_requests": 0,
        "custody": await custody(),
        "originals": {},
        "controlled_faults": {},
    }
    for f in public.read_suite().tasks:
        result["originals"][f.name] = await public_check(f, f.editable)
        if f.name in FAULTS:
            result["controlled_faults"][f.name] = await public_check(f, FAULTS[f.name])
    return result


if __name__ == "__main__":
    print(canonical(asyncio.run(offline())))
