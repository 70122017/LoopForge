"""Offline audit of selected pool trials, actual rewrites and older development cases."""

import gzip
import json
from collections import defaultdict
from copy import deepcopy

from packages.benchmark import rotating_review as review
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_combination import render_feedback
from packages.optimizers.skillopt_decisions import decision_context

ARCHIVE = review.study.ARCHIVE


def checkset(task, answers):
    passed = set()
    for case, answer in answers.items():
        result = review.grade(task, {"case": case, "content": answer})
        passed.update(case + f for f in result["checks"] if f.startswith("/"))
        if result["ok"]:
            passed.add(case + "$")
    return passed


def recorded(delta, keymap, name):
    return {keymap[k] + field for k, field in delta[name]}


def evidence_coverage(task, trace, step, old):
    """Check only our added evidence, not native SkillOpt history or model attention."""
    if not old:
        return {}
    previous = trace["attempts"][step["round"] - 2]["combination_review"]
    prior = step["combination_feedback"]
    results = {}
    for stage in ("analyst", "merge", "ranking", "rewrite"):
        note = decision_context(deepcopy(step), stage, trace["skill_aware"])
        if stage in prior["sent_to"]:
            note += render_feedback(previous, prior["working"])
        results[stage] = sorted(k for k in old if task["cases"][k]["question"] in note)
    return results


def audit(task, run, arm):
    trace = run["trace"]
    ordered = list(review.study.training(task, arm)["cases"])
    ids = {f"D{i}": key for i, key in enumerate(ordered, 1) if key.startswith("D")}
    rows = iter(x for x in run["receipts"] if x["role"] == "target" and not x["probe"])
    by_version = defaultdict(dict)
    candidates = {}
    for batch in trace["batches"]:
        answers = [next(rows) for _ in batch["case_ids"]]
        if batch["partition"] == "validation":
            continue
        version = batch["version_id"]
        by_version[version].update({r["case"]: r["content"] for r in answers})
        cid = batch["candidate_id"]
        if cid is not None and trace["attempts"][batch["round"] - 1]["candidate_id"] == cid:
            require(
                all(r["system_sha"] == digest(run["versions"][str(cid)]) for r in answers),
                "candidate text drift",
            )
            candidates[cid] = {r["case"]: r["content"] for r in answers}
    seen = set()
    report = []
    for step in trace["attempts"]:
        idx = step["round"]

        keys = (
            [ids[k] for k in trace["proposal_verification"]["batches"][idx - 1]]
            if arm == "B"
            else list(ids.values())
        )
        old = seen - set(keys)
        seen.update(keys)
        # Native no-op, empty pool or cache hit: no new paired rollout.
        if "candidate_id" not in step or "verification" not in step:
            continue
        verification = step["verification"]
        final = candidates[step["candidate_id"]]
        require(set(final) == seen, "unexpected rollout coverage")
        parent = by_version[step["parent_version_id"]]

        before = checkset(task, {k: parent[k] for k in keys})
        after = checkset(task, {k: final[k] for k in keys})
        fixes, losses = set(), set()
        selected = step["ranking"]["selected_indices"]
        same = []
        pool = step["merged_suggestions"] if "merged_suggestions" in step else step["merged_edits"]
        require(
            [pool[i] for i in selected] == step.get("selected_suggestions", step.get("edits")),
            "selected payload drift",
        )
        for i in selected:
            entry = verification["pool_evidence"][i]
            trial = verification[entry["source"]][entry["trial"] - 1]
            require(trial["proposal"] == pool[i], "pool drift")
            if "answers" not in trial:
                # A failed trial is not evidence for or against any repair.
                continue
            passed = checkset(task, dict(zip(keys, trial["answers"], strict=True)))
            require(
                before - passed == recorded(trial["development"], ids, "lost_checks")
                and passed - before == recorded(trial["development"], ids, "restored_checks"),
                "trial delta",
            )
            fixes.update(passed - before)
            losses.update(before - passed)
            same.append(trial["draft"] == run["versions"][str(step["candidate_id"])])
        require(
            recorded(verification["merged"]["development"], ids, "lost_checks") == before - after,
            "combined delta",
        )
        older_loss = checkset(task, {k: parent[k] for k in old}) - checkset(
            task, {k: final[k] for k in old}
        )
        combined = step["combination_review"]
        require(
            {ids[k] + "$" for k in combined["regressed"]}
            == {k for k in (before - after) | older_loss if k.endswith("$")},
            "review drift",
        )
        raw_only = {
            ids[k] + "$"
            for row in combined["standalone_only"]
            for k in row["fixes_missing_in_combination"]
        }
        cross = step.get("cross_batch", {})
        repaired = {ids[f"D{i}"] + field for i, field in cross.get("previous_repairs", [])}
        entry = repaired - checkset(task, {k: parent[k] for k in old})
        missing = repaired - checkset(task, final)
        for expected, record in [
            (entry, "working_repairs_missing"),
            (missing, "previous_repairs_missing"),
        ]:
            require(
                expected == {ids[f"D{i}"] + name for i, name in cross.get(record, [])},
                "repair trace drift",
            )
        report.append(
            {
                "round": idx,
                "decision": step["decision"],
                "selected": selected,
                "matches_selected_trial": any(same),
                "selected_repairs": sorted(fixes),
                "not_preserved": sorted(fixes - after),
                "missing_from_raw_contrasts": sorted(
                    k for k in fixes - after - raw_only if k.endswith("$")
                ),
                "current_losses": sorted(before - after),
                "unseen_in_selected_trials": sorted(before - after - losses),
                "older_losses": sorted(older_loss),
                "old_questions_in_added_evidence": evidence_coverage(task, trace, step, old),
                "prior_repairs_missing_on_entry": sorted(entry),
                "prior_repairs_missing_after": sorted(missing),
            }
        )
    return report


def collect():
    data = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
    require(review.assess(data) == load(ARCHIVE / "summary.json"), "archive drift")
    return {
        n: {a: audit(data["plan"]["tasks"][n], g[a], a) for a in "AB"}
        for n, g in data["results"].items()
    }


if __name__ == "__main__":
    report = collect()
    require(report == load(ARCHIVE / "retention.json"), "retention report drift")
    print("Verified all 16 rounds.")
