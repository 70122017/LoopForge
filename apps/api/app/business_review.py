"""Freeze workbench risk definitions and explain local pairs without changing scores."""

from packages.evaluation.business_risk import Risk, classify, explain, validated_rules
from packages.evaluation.skill_bundle import encode, parse


def freeze_rules(context, items, rules):
    if not rules:
        return
    if context["mode"] not in ("imported", "automatic") or (
        context["mode"] == "imported" and not {"V1", "V2"} <= set(context["variants"])
    ):
        raise ValueError("unsupported_risk")
    context["risk_rules"] = [
        rule.model_dump() for rule in validated_rules(context["grader"], items, rules)
    ]


def details(job, archive):
    ctx = job.snapshot["context"]
    if ctx["mode"] not in ("imported", "automatic") or ctx["grader"] != "strict_json":
        return None
    rules = [Risk.model_validate(v) for v in ctx.get("risk_rules", [])]
    items = [
        parse(line)
        for line in job.snapshot["spec"]["files"]["dataset.jsonl"].splitlines()
        if line.strip()
    ]
    refs = {v["id"]: v["expected"] for v in items}
    grid = {(t.key.case, t.key.repeat, t.variant): t for t in archive.trials.values()}
    pairs = []
    for uid, ref in refs.items():
        applicable = [rule for rule in rules if rule.applies(ref)]
        for rep in range(1, archive.report.repeats + 1):
            before, after = [
                explain(grid[uid, rep, arm], ref, grid[uid, rep, arm].answer)
                for arm in ("V1", "V2")
            ]
            pairs.append(
                {
                    "case": uid,
                    "repeat": rep,
                    "before": before,
                    "after": after,
                    "hits": [
                        {
                            "name": rule.name,
                            "before": classify(rule, before, ref),
                            "after": classify(rule, after, ref),
                        }
                        for rule in applicable
                    ],
                }
            )
    return {
        "questions": {
            v["id"]: {
                "prompt": v["prompt"],
                "inputs": {
                    k: val if isinstance(val, str) else encode(val) for k, val in v["input"].items()
                },
            }
            for v in items
        },
        "rules": ctx.get("risk_rules", []),
        "references": {uid: {k: encode(v) for k, v in ref.items()} for uid, ref in refs.items()},
        "pairs": pairs,
    }
