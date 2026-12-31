"""Development observations for native SkillOpt. Never select an edit, parent or winner."""

import difflib
import hashlib
from collections import defaultdict


def _answers(batch):
    return {
        score.test_case_id: row.answer for score, row in zip(batch.scores, batch.rows, strict=True)
    }


def entry_evidence(cases, keys, working, retained, repairs, prior):
    """Use only overlapping measured rows. A refreshed SAR copy is not the winner."""
    labels = {c.id: key for c, key in zip(cases, keys, strict=True)}
    answers = _answers(working)
    baseline = _answers(retained) if retained is not None else {}
    current = working.values
    best = retained.values if retained is not None else {}
    gains = defaultdict(set)
    for i, field in repairs:
        gains[i].add(field)
    result = {
        "has_accepted_draft": retained is not None,
        "lost_on_entry": {},
        "repairs_preserved": {},
        "repairs_missing": {},
        "unobserved": [],
        "examples": {},
    }
    previous = {row["case"]: row for row in prior["counterexamples"]} if prior else {}
    previous_losses = set(previous)
    if prior and "selected_trials" in prior:
        result["previous_selection"] = prior["selection"]
        result["previous_selected_trials"] = prior["selected_trials"]
        for row in prior["selected_trials"]["items"]:
            previous_losses.update(k for k, _ in row.get("not_preserved", []))
    for case in cases:
        i = case.id
        key = labels[i]
        if retained is not None and i not in baseline:
            result["unobserved"].append(key)
        passed = working.checks[i] | ({"$"} if current[i] else set())
        if i in baseline:
            accepted_checks = retained.checks[i] | ({"$"} if best[i] else set())
            lost = sorted(f for f in accepted_checks - passed if not f.startswith("#"))
            if lost:
                result["lost_on_entry"][key] = lost
        for tag, fields in (
            ("repairs_preserved", gains[i] & passed),
            ("repairs_missing", gains[i] - passed),
        ):
            if fields:
                result[tag][key] = sorted(fields)
        if gains[i] or key in result["lost_on_entry"] or key in previous_losses:
            example = {
                "question": case.question,
                "reference": case.expected_answer,
                "working": answers[i],
            }
            if i in baseline and baseline[i] != answers[i]:
                example["last_accepted"] = baseline[i]
            if key in previous:
                row = previous[key]
                example["previous_loss"] = {
                    "before": row["before"],
                    "after": row["after"],
                    "checks": row["lost_checks"],
                }
            result["examples"][key] = example
    return result


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _selected(attempt):
    verification = attempt["verification"]
    pool = attempt.get("merged_suggestions", attempt.get("merged_edits", []))
    table = verification["pool_evidence"]
    for i in attempt["ranking"]["selected_indices"]:
        if type(i) is not int or not 0 <= i < len(table):
            yield {"index": i, "status": "unmatched"}, None
            continue
        entry = table[i]
        row = verification[entry["source"]][entry["trial"] - 1]
        meta = {k: entry[k] for k in ("index", "source", "trial", "status")}
        if entry["index"] != i or i >= len(pool) or row["proposal"] != pool[i]:
            yield {**meta, "status": "unmatched"}, None
        elif row["status"] not in {"measured", "reused"} or "development" not in row:
            yield meta, None
        else:
            yield {**meta, "draft_sha256": sha(row["draft"])}, row


def selected_edits(attempt, parent):
    """Bind the diff and its counterexamples to the actual tested draft and working copy."""
    v = attempt["verification"]
    if v["parent_sha256"] != sha(parent):
        raise ValueError("试稿与正式改稿的工作版本不一致")
    result = {"parent_sha256": v["parent_sha256"], "items": [], "conflicts": {}}
    outputs = defaultdict(dict)
    for meta, trial in _selected(attempt):
        result["items"].append(meta)
        if trial is None:
            continue
        meta["diff"] = "\n".join(
            difflib.unified_diff(
                parent.split("\n"),
                trial["draft"].split("\n"),
                fromfile="working",
                tofile="tested",
                lineterm="",
                n=1,
            )
        )
        delta = trial["development"]
        meta["net"] = delta["net"]
        for k, answer in zip(v["trial_keys"], trial["answers"], strict=True):
            outputs[k][str(meta["index"])] = answer
    # Every failed working example and every harmed success has a local reference.
    # Ignore purely cosmetic variation on cases all drafts got right.
    for k, answers in outputs.items():
        witness = attempt["working_development"]["examples"].get(k) or v["pool_witnesses"].get(k)
        if witness and len(set(answers.values())) > 1:
            result["conflicts"][k] = {"reference": witness["reference"], "by_pool_index": answers}
    return result


def selected_outcomes(attempt, content):
    """Compare like-for-like on the focus batch. Never treat an unmeasured item as a success."""
    v = attempt["verification"]
    combined = v["merged"]["development"]

    def pairs(data, key):
        whole = "fixed" if key == "restored_checks" else "regressed"
        return {tuple(p) for p in data[key]} | {(k, "$") for k in data[whole]}

    fixed = pairs(combined, "restored_checks")
    lost = pairs(combined, "lost_checks")
    known_losses = set()
    result = {"items": [], "combination_sha256": sha(content)}
    for meta, trial in _selected(attempt):
        result["items"].append(meta)
        if trial is None:
            continue
        own = trial["development"]
        restored = pairs(own, "restored_checks")
        hurt = pairs(own, "lost_checks")
        known_losses.update(hurt)
        meta.update(
            same_text=trial["draft"] == content,
            preserved=sorted(restored & fixed),
            not_preserved=sorted(restored - fixed),
            shared_losses=sorted(hurt & lost),
        )
    items = result["items"]
    result["new_losses"] = (
        sorted(lost - known_losses) if items and all("preserved" in i for i in items) else None
    )
    return result
