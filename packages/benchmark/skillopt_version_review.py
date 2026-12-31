"""Reconstruct extra development measurements from actual training receipts only."""

from collections import Counter

from packages.benchmark import skillopt_offline as offline
from packages.benchmark.materials import digest
from packages.benchmark.rotating_study import training
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_measurements import binary, compact_repeats
from packages.optimizers.skillopt_probes import Question, delta
from packages.optimizers.skillopt_retention import sha


def check_run(run, task, options, label, epochs):
    trace = run["trace"]
    require(
        trace["repeat_mode"] == options["repeat_mode"]
        and trace["history_probes"] == options["history"]
        and trace["skill_update_mode"] == options["update_mode"],
        "configuration drift",
    )
    pool = [k for k, c in training(task, "B")["cases"].items() if c["partition"] == "train"]
    keys = {f"D{i}": k for i, k in enumerate(pool, 1)}
    questions = {
        key: Question(key, task["cases"][k]["question"], task["cases"][k]["expected_answer"])
        for key, k in keys.items()
    }
    extras = [r for r in run["receipts"] if r.get("observation")]
    require(
        all(r["probe"] and r["role"] == "target" and r["case"] in pool for r in extras),
        "non-development probe",
    )
    normal = iter(r for r in run["receipts"] if r["role"] == "target" and not r["probe"])
    by_version = {}
    for b in trace["batches"]:
        for i in b["case_ids"]:
            row = next(normal)
            if b["partition"] == "train":
                require(row["case"] == pool[i - 1], "development order")
                by_version[b["version_id"], row["case"]] = row
    require(next(normal, None) is None, "unaccounted rollout")
    observed = 0
    prior = set()
    counts = Counter()
    execution = []
    for step, b in zip(trace["attempts"], trace["dataloader"]["batches"], strict=True):
        n = step["round"]
        focus = {f"D{i + 1}" for i in b["positions"]}
        v = step.get("verification", {})
        indices = step.get("ranking", {}).get("selected_indices", [])
        entry = {"round": n, "selected": indices, "decision": step["decision"]}
        if options["update_mode"] == "patch":
            statuses = step.get("edit_statuses", [])
            require(len(statuses) == len(step.get("edits", [])), "patch status count drift")
            entry["edit_statuses"] = statuses
        elif "rewrite" in step:
            rewrite = step["rewrite"]
            if v:
                require(rewrite["parent_sha256"] == v["parent_sha256"], "rewrite parent drift")
            entry["rewrite_returned"] = rewrite["candidate_sha256"] is not None
        execution.append(entry)
        history = v.get("history_sample", {})
        require(set(history) <= prior and not (set(history) & focus), "future or current history")
        require(not history or options["history"], "history disabled")
        groups = Counter(history.values())
        require(groups <= Counter(repaired=4, recurred=2, stable=2), "history quotas")
        counts.update(groups)
        prior.update(focus)

        def original(k, version):
            return by_version[version, keys[k]]

        rows = iter(r for r in extras if r["step"] == n)

        def take(tag, key, rows=rows):
            nonlocal observed
            r = next(rows, None)
            require(
                r and r["observation"] == tag and r["case"] == keys[key],
                "missing or reordered measurement",
            )
            observed += 1
            return r

        if history:
            samples = [questions[k] for k in history]
            previous = [original(k, step["parent_version_id"])["content"] for k in history]
            require(previous == v["history_baseline"], "wrong history parent")
            cached = {}
            for trial in v["trials"] + v.get("pool_trials", []):
                if "draft" not in trial:
                    continue
                h = digest(trial["draft"])
                if trial["status"] == "measured":
                    observed_rows = [take("history", k) for k in history]
                    require(all(r["system_sha"] == h for r in observed_rows), "wrong history draft")
                    cached[h] = [r["content"] for r in observed_rows]
                answers = previous if trial["status"] == "unchanged" else cached[h]
                require(
                    answers == trial["history_answers"]
                    and trial["earlier_development"]
                    == delta(offline.GRADER, samples, previous, answers),
                    "history grade changed",
                )
        if "candidate_id" in step and v:
            info = step["repeat_measurement"]
            feedback = step["combination_review"].get("repeated_development")
            require(
                feedback
                == (compact_repeats(info) if options["repeat_mode"] == "feedback" else None),
                "repeat feedback drift",
            )
            require(
                len(info["samples"]) == min(4, len(prior)) and info["samples"].keys() <= prior,
                "repeat scope",
            )
            versions = {
                "parent": step["parent_version_id"],
                "candidate": next(
                    b["version_id"]
                    for b in trace["batches"]
                    if b["candidate_id"] == step["candidate_id"] and b["round"] == n
                ),
            }
            require(
                info["sha256"]["parent"] == v["parent_sha256"]
                and info["sha256"]["candidate"] == sha(run["versions"][str(step["candidate_id"])]),
                "repeat version drift",
            )
            require(info["order"] == ["parent", "candidate", "candidate", "parent"], "repeat order")
            seen = Counter()
            for side in info["order"]:
                tag = "repeat_" + side
                seen[side] += 1
                for key, item in info["samples"].items():
                    first = original(key, versions[side])
                    repeat = take(tag, key)
                    require(
                        first["n"] < repeat["n"]
                        and first["request_sha256"] == repeat["request_sha256"]
                        and first["system_sha"] == repeat["system_sha"],
                        "repeat request changed",
                    )
                    for index, row in ((0, first), (seen[side], repeat)):
                        vector = binary(offline.GRADER, questions[key], row["content"])
                        require(
                            vector
                            == {field: values[index] for field, values in item[side].items()},
                            "repeat score drift",
                        )
                        epochs[index][f"{label}/{n}/{side}/{keys[key]}"] = (
                            row["request_sha256"],
                            vector,
                        )
        require(next(rows, None) is None, "extra observation")
    require(observed == len(extras), "unmatched measurement")
    repeat_steps = sorted({r["step"] for r in run["receipts"] if r.get("repeat_input")})
    history_steps = sorted({r["step"] for r in run["receipts"] if r.get("history_input")})
    require(
        not repeat_steps or (options["repeat_mode"] == "feedback" and min(repeat_steps) > 1),
        "repeat feedback leak",
    )
    require(not history_steps or (options["history"] and min(history_steps) > 1), "history leak")
    return {
        "execution": execution,
        "repeat_feedback_steps": repeat_steps,
        "history_feedback_steps": history_steps,
        "history_draws": dict(counts),
        "calls": dict(Counter(r["observation"] for r in extras)),
        "shared_calls": sum(r["shared"] for r in extras),
    }


def measurements(record, comparison):
    epochs = [{} for _ in range(3)]
    reports = {}
    for name, task in record["plan"]["tasks"].items():
        for arm in comparison.VERSIONS:
            label = f"{name}/{arm}"
            reports[label] = check_run(
                record["results"][name][arm], task, comparison.options(arm), label, epochs
            )
    return {"paths": reports, "repeat": offline.repeat_scores(epochs) if epochs[0] else None}
