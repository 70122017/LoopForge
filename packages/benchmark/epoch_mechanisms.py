"""Read-only replay of contract checks and official gate projections on fixed proposals."""

import gzip
import json
from collections import Counter

from packages.benchmark import epoch_pairs, epoch_repeat
from packages.benchmark.epoch_study import GRADER, digest, events, require, score
from packages.optimizers.skillopt_review import UnsafeEdit, check_protected, protection_diagnostic


def explain_block(p, run, event):
    from skillopt.optimizer.skill import apply_patch_with_report
    from skillopt.optimizer.slow_update import (
        inject_empty_slow_update_field,
        replace_slow_update_field,
    )

    parent = run["versions"].get(str(event["parent_candidate_id"]), p["seed"])
    if event["parent_version_id"] == run["trace"].get("placeholder_version_id"):
        parent = inject_empty_slow_update_field(parent)
    if "positions" in event:
        raw = run["receipts"][-1]
        require(raw["role"] == "optimizer", "missing slow response")
        proposed = replace_slow_update_field(
            parent, json.loads(raw["content"])["slow_update_content"]
        )
    else:
        proposed, _ = apply_patch_with_report(parent, {"edits": event["edits"]})
    try:
        check_protected(p["seed"], proposed, p["protected"])
    except UnsafeEdit as exc:
        require(str(exc) == event["gap"], "different protection reason")
        info = protection_diagnostic(p["seed"], proposed, p["protected"])
        if "protection" in event:
            require(info == event["protection"], "protection diagnostic drift")
        return {"parent": digest(parent), "proposal": digest(proposed), "gap": str(exc), **info}
    raise ValueError("protection decision changed")


def gate_projection(before, after, step):
    """Fixed validation rows only. Soft input here means fraction of five correct keys."""
    from skillopt.evaluation.gate import evaluate_gate, select_gate_score

    result = {}
    for metric in ("hard", "soft", "mixed"):
        value = select_gate_score(before[0] / 12, before[1] / 60, metric)
        decision = evaluate_gate(
            "new",
            after[0] / 12,
            "current",
            value,
            "current",
            value,
            0,
            step,
            cand_soft=after[1] / 60,
            metric=metric,
        )
        result[metric] = decision.action.startswith("accept")
    return result


def validations(run, p):
    rows = iter(x for x in run["receipts"] if x.get("phase") == "validation")
    scores = {}
    for batch in run["trace"]["batches"]:
        if batch["partition"] != "validation":
            continue
        data = [next(rows) for _ in batch["case_ids"]]
        require([x["case"] for x in data] == [f"V{i:02}" for i in range(1, 13)], "validation order")
        scored = [score(GRADER, p["cases"][x["case"]], x["content"]) for x in data]
        require([x["ok"] for x in scored] == batch["scores"], "validation changed")
        scores[batch["candidate_id"]] = [
            sum(x["ok"] for x in scored),
            sum(k.startswith("/") for x in scored for k in x["checks"]),
        ]
    require(next(rows, None) is None, "extra validation")
    return scores


def losses(delta):
    return {
        str(x["case_id"]): [k[1:] for k in x["fields"] if k.startswith("/")]
        for x in delta["lost_checks"]
        if any(k.startswith("/") for k in x["fields"])
    }


def inspect_training(record):
    """No locked questions, no change to gate, no branching to a different parent."""
    report = {"blocks": {}, "proposals": {}, "projection": {}}
    for name, group in record["results"].items():
        p = record["plan"]["tasks"][name]
        for tag, run in group["search"].items():
            val = validations(run, p)
            for e in events(run):
                key = f"{name}-{tag}-{e['round']}-" + ("slow" if "positions" in e else "ordinary")
                if e.get("protection") or e.get("gap") == "输出约定或权限声明被改动":
                    report["blocks"][key] = explain_block(p, run, e)
                if (
                    e.get("decision") not in ("accepted", "insufficient_gain")
                    or e.get("candidate_id") is None
                ):
                    continue
                before, after = val[e["parent_candidate_id"]], val[e["candidate_id"]]
                gates = gate_projection(before, after, e["round"])
                require(gates["hard"] == (e["decision"] == "accepted"), "official gate changed")
                report["proposals"][key] = {
                    "before": before,
                    "after": after,
                    "gates": gates,
                    "dev_wrong_again": e["development"]["regressed"],
                    "validation_wrong_again": e["validation"]["regressed"],
                    "dev_lost": losses(e["development"]),
                    "validation_lost": losses(e["validation"]),
                }
                if "positions" in e:
                    # A correct comparison pair is visible to the upstream analyst.
                    # Measure what the resulting edit lost on those exact cases.
                    item = report["proposals"][key]
                    stable = {
                        str(pair["case_id"])
                        for pair in e["pairs"]
                        if pair["category"] == "stable_success"
                    }
                    item["stable_success_lost"] = {
                        cid: keys for cid, keys in item["dev_lost"].items() if cid in stable
                    }
    for metric in ("hard", "soft", "mixed"):
        selected = [r for r in report["proposals"].values() if r["gates"][metric]]
        report["projection"][metric] = {
            "selected": len(selected),
            "validation_new_errors": sum(bool(r["validation_wrong_again"]) for r in selected),
            "validation_field_loss": sum(bool(r["validation_lost"]) for r in selected),
            "development_field_loss": sum(bool(r["dev_lost"]) for r in selected),
        }
    return report


def archived(folder):
    return inspect_training(json.loads(gzip.decompress((folder / "receipts.json.gz").read_bytes())))


if __name__ == "__main__":
    for folder in [epoch_repeat.EVIDENCE, epoch_pairs.EVIDENCE]:
        if folder.is_dir():
            out = archived(folder)
            print(
                folder.name,
                len(out["proposals"]),
                Counter(b["kind"] for b in out["blocks"].values()),
                out["projection"],
            )
            for k, v in out["proposals"].items():
                if k.endswith("slow") and v["gates"]["hard"]:
                    print(k, v)
