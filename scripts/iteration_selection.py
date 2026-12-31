"""Read-only diagnostics of archived selection and actual editor inputs. Never rerank."""

import argparse
import gzip
import json
import re
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from packages.benchmark import gepa_skill_v3_review as v3
from packages.benchmark import skillopt_candidates as pool
from packages.benchmark import skillopt_candidates_review as diagnostic
from packages.benchmark import skillopt_matched_review as matched
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require, write
from packages.benchmark.skillopt_retrospective import GRADER, grade
from packages.evaluation.comparison import EvaluationResult, TrialKey, fingerprint
from packages.evaluation.iteration_report import observations, paired_delta, three_version
from scripts.iteration_baseline import archive_baselines
from scripts.iteration_progress_replay import replay_arm

ATTRIBUTION_COLUMNS = (
    "status",
    "new_repairs",
    "restored",
    "lost_repairs",
    "new_harms",
    "unchanged",
)


def receipts(folder):
    with gzip.open(folder / "receipts.json.gz", "rt", encoding="utf-8") as stream:
        return json.load(stream)


def diagnostic_panels(plan, raw):
    usage = load(pool.ARCHIVE / "summary.json")["usage"]
    require(
        digest(raw) == usage["receipts_sha"] and digest(plan) == usage["plan_sha"],
        "diagnostic receipt or plan drift",
    )
    answers = diagnostic.group(plan, raw)
    require(
        len(raw["rows"]) == len(plan["order"]) == 2 * len(answers)
        and all(set(pair) == {1, 2} for pair in answers.values()),
        "missing diagnostic answer",
    )
    # Keep the archived grader's actual outcomes. group() verified each wire hash above.
    panels = {n: {label: {} for label in labels} for n, labels in plan["skills"].items()}
    grader = fingerprint(pool.runner.site.GRADER.model_dump())
    for r, n, q, label, request_sha in plan["order"]:
        answer = answers[n, q, label][r]
        expected = plan["dev"][n][q]["expected_answer"]
        panels[n][label][q, r] = EvaluationResult(
            TrialKey(n, "diagnostic", q, r, label),
            request_sha,
            bool(answer["ok"]),
            fields={
                k: "correct" if k in answer["fields"] else "wrong_value"
                for k in json.loads(expected)
            },
            grader_sha=grader,
            answer_sha=fingerprint(expected),
        )
    return panels


def validation_sets(task, run):
    """Regrade by body, preserving which cases changed even on score ties."""
    groups = defaultdict(dict)
    expected = {q for q in task["cases"] if q.startswith("V")}
    for row in run["receipts"]:
        q = row["case"]
        if q in expected:
            group = groups[row["system_sha"]]
            require(q not in group, "duplicate validation")
            group[q] = grade(row["content"], task["cases"][q]["expected_answer"])[0]
    require(
        len(expected) == 12 and all(g.keys() == expected for g in groups.values()),
        "incomplete validation",
    )
    return {body: {q for q in group if group[q]} for body, group in groups.items()}


def change(panels, parent, proposal, cases, protected):
    delta = paired_delta(panels, parent, proposal, protected)
    before, after = panels[parent], panels[proposal]
    net = {k: int(after[k].passed) - int(before[k].passed) for k in before}
    return {
        "net": delta["net"],
        "fixed": delta["fixed_ids"],
        "harmed": delta["harmed_ids"],
        "lost_fields": delta["harmed_fields"],
        "clean": bool(delta["fixed"]) and not delta["harmed"] and not delta["harmed_fields"],
        "by_repeat": [sum(v for (_, r), v in net.items() if r == rep) for rep in (1, 2)],
        "by_panel": [
            sum(v for (q, _), v in net.items() if cases[q]["panel"] == p) for p in ("A", "B")
        ],
    }


def compare_arm(plan, panels, record, n, arm):
    meta = plan["versions"][n]
    texts = plan["skills"][n]
    cases = plan["dev"][n]
    run = record["results"][n][arm]
    task = record["plan"]["tasks"][n]
    val = validation_sets(task, run)
    lineage = {
        i: (body, parent, action) for i, _, action, body, parent, *_ in coverage(arm, run, task)
    }
    scores = {k: sum(row.passed for row in panel.values()) for k, panel in panels.items()}
    repeats = len({r for r, business, *_ in plan["order"] if business == n})
    protected = {k for row in panels["seed"].values() for k in row.fields}
    aliases = {body: k for k, body in texts.items()}
    checkpoints = {
        k: aliases[body] for k, body in record["frozen"][n].items() if k.startswith(arm + "-")
    }
    rows = []
    unique = {}
    for label, item in meta.items():
        if item["arm"] != arm:
            continue
        key, parent = item["key"], item["parent"]
        require(
            lineage[item["round"]] == (texts[key], texts[parent], item["action"]),
            "diagnostic parent or proposal drift",
        )
        hits, previous = (val[digest(texts[k])] for k in (key, parent))
        require(
            (len(previous), len(hits)) == (item["before"], item["validation"]),
            "case scores differ from decision",
        )
        unique[key] = len(hits)
        references = {
            "parent": parent,
            "seed": "seed",
            **{k.split("-")[1]: v for k, v in checkpoints.items()},
        }
        rows.append(
            {
                "business": n,
                "proposal": label,
                **item,
                "changed": parent != key,
                "validation_fixed": sorted(hits - previous),
                "validation_harmed": sorted(previous - hits),
                "parent_hits": scores[parent],
                "hits": scores[key],
                "references": references,
                "attribution": three_version(
                    panels,
                    "seed",
                    parent,
                    key,
                    None,
                    questions=len(cases),
                    repeats=repeats,
                    partition="diagnostic",
                ),
                "vs": {
                    name: change(panels, k, key, cases, protected) for name, k in references.items()
                },
            }
        )
    # Compare within one search only. Reused text is one point, never an extra vote.
    comparisons = Counter()
    for a, b in combinations(unique, 2):
        dv, dt = unique[a] - unique[b], scores[a] - scores[b]
        if not dv:
            comparisons["validation_tie" if dt else "both_tie"] += 1
        elif not dt:
            comparisons["diagnostic_tie"] += 1
        else:
            comparisons["agree" if dv * dt > 0 else "reverse"] += 1
    return rows, dict(comparisons)


def instruction_inputs(stage, user, prior):
    """Trace verbatim instructions in the payload, never matches in skill text or history."""
    if stage == "merge":
        title = r"(?:Patches to merge|Two pre-merged patch groups)"
    elif stage == "rewrite":
        title = "Selected Revise Suggestions"
    else:
        return None
    markers = list(re.finditer(rf"(?m)^## {title}[^\n]*\n(?:Group [^\n]+\n)*\s*", user))
    if len(markers) != 1:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(user, markers[0].end())
        if not isinstance(payload, list):
            return None
        if stage == "merge":
            payload = [edit for group in payload for edit in group["revise_suggestions"]]
        instructions = [item["instruction"] for item in payload]
    except (ValueError, KeyError, TypeError):
        return None
    if not all(isinstance(x, str) and x for x in instructions):
        return None
    # A merge may copy earlier text verbatim. Report every match, not a causal attribution.
    return [{"sha": digest(x), "matching_requests": prior.get(x, [])[:]} for x in instructions]


def history_fields(text, pool_ids):
    """Only explicit field lists from history, not guesses based on advice."""
    fields = defaultdict(list)
    for names, ids in re.findall(r'json_wrong(\[[^\n]*?\])" \(×\d+, tasks: ([0-9, ]+)\)', text):
        for token in ids.split(","):
            fields[pool_ids[int(token)]].append(sorted(json.loads(names)))
    return dict(fields)


def trajectory_checks(user, pool_ids, cases, answers, ids):
    """Compare each archived trajectory in isolation with the actual pre-edit answer."""

    def matches(block, prefix, value):
        return re.findall(r"(?m)^" + re.escape(prefix) + "(.*)$", block) == [value]

    blocks = defaultdict(list)
    for pos, block in re.findall(
        r"(?ms)^### Trajectory \d+ \(id=(\d+)\)\n(.*?)(?=^### Trajectory |\Z)", user
    ):
        if int(pos) < len(pool_ids):
            blocks[pool_ids[int(pos)]].append(block)
    checks = {}
    for key in sorted(ids | blocks.keys()):
        fields = checks[key] = dict.fromkeys(
            ("question", "reference", "actual", "failure_reason"), "unknown"
        )
        if len(blocks[key]) != 1:
            continue
        block = blocks[key][0]
        question, ref = cases[key]["question"], cases[key]["expected_answer"]
        fields["question"] = (
            "verified"
            if all(matches(block, tag, question) for tag in ("Task: ", "[user] "))
            else "mismatch"
        )
        fields["reference"] = (
            "verified" if matches(block, "#### Hidden Reference\n", ref) else "mismatch"
        )
        if len(answers[key]) != 1:
            continue
        actual = answers[key][0]
        fields["actual"] = "verified" if matches(block, "[assistant] ", actual) else "mismatch"
        wrong = GRADER.wrong_fields(actual, ref)
        reasons = re.findall(r"(?m)^Failure reason: (.*)$", block)
        if not wrong and not reasons:
            fields["failure_reason"] = "not_applicable"
        else:
            fields["failure_reason"] = "mismatch"
            if wrong and len(reasons) == 1 and reasons[0].startswith("json_wrong"):
                try:
                    if json.loads(reasons[0].removeprefix("json_wrong")) == wrong:
                        fields["failure_reason"] = "verified"
                except ValueError:
                    pass
    return checks


def feedback(cohort, n, task, arm, run, relapses=None):
    """Count literal full questions separately from IDs and summaries in the wire messages."""
    pool_ids = list(matched.study.base.training(task, "B")["cases"])
    rows = []
    for step, batch in enumerate(matched.study.base.batches(), 1):
        expected = {pool_ids[i] for i in batch}
        edits = [r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == step]
        selected = []
        if arm == "official":
            attempt = run["trace"]["attempts"][step - 1]
            calls = attempt["calls"]
            selected = attempt["selected_suggestions"]
            parent = attempt["parent_candidate_id"]
            version = task["seed"] if parent is None else run["versions"].get(str(parent))
            parent_sha = digest(version) if version is not None else None
            answers = defaultdict(list)
            for receipt in run["receipts"]:
                if (
                    receipt["role"] == "target"
                    and receipt["step"] == step
                    and receipt["case"] in expected
                    and not receipt["probe"]
                    and parent_sha
                    and receipt["system_sha"] == parent_sha
                    and edits
                    and receipt["n"] < edits[0]["n"]
                ):
                    answers[receipt["case"]].append(receipt["content"])
        else:
            calls = [{"stage": arm}] * ({"direct": 1, "single": 1, "double": 2}[arm])
        stage_ids = defaultdict(set)
        prior = defaultdict(list)
        messages = []
        for row, call in zip(edits, calls, strict=True):
            stage = call["stage"]
            body = row["editor_input"]
            require(digest(body) == row["request_sha256"], "editor fingerprint")
            text = "\n".join(m["content"] for m in body["messages"])
            ids = {q for q, c in task["cases"].items() if c["question"] in text}
            require(ids <= expected, "unexpected question in editor input")
            if arm != "official":
                require(ids == expected, "missing development example")
            stage_ids[stage].update(ids)
            # SkillOpt also uses zero-based task positions in its history, e.g. "tasks: 11".
            positions = {
                pool_ids[int(token)]
                for group in re.findall(r"tasks: ([0-9, ]+)\)", text)
                for token in group.split(",")
                if token.strip()
            }
            mentioned = positions | {
                q for q in pool_ids if re.search(rf"(?<!\w){re.escape(q)}(?!\w)", text)
            }
            user = body["messages"][-1]["content"]
            inputs = instruction_inputs(stage, user, prior)
            present = None
            if stage == "rewrite" and inputs is not None:
                requested = Counter(i["sha"] for i in inputs)
                present = sum(
                    (requested & Counter(digest(s["instruction"]) for s in selected)).values()
                )
            reflection = None
            if stage == "analyst":
                for kind, marker in (
                    ("success", "## Successful Trajectories ("),
                    ("failure", "## Failed Trajectories ("),
                ):
                    if marker in user:
                        require(kind == call["source"], "reflection source mismatch")
                        reflection = kind
            issue = call.get("response_issue", {}).get("code")
            if stage in ("analyst", "merge") and not issue:
                response = json.loads(row["content"])
                actual = response.get("patch", response)["revise_suggestions"]
                instructions = [item["instruction"] for item in actual]
                require(
                    instructions == [item["instruction"] for item in call["proposals"]],
                    "proposal source mismatch",
                )
                for instruction in dict.fromkeys(instructions):
                    prior[instruction].append(row["n"])
            messages.append(
                {
                    "request": row["n"],
                    "stage": stage,
                    "reflection": reflection,
                    "trajectory_checks": trajectory_checks(
                        user, pool_ids, task["cases"], answers, ids
                    )
                    if stage == "analyst"
                    else None,
                    "response_issue": issue,
                    "instruction_inputs": inputs,
                    "examples": sorted(ids),
                    "history": "## Previous Steps in This Epoch" in text or "## 修改历史" in text,
                    "history_fields": history_fields(text, pool_ids),
                    "mentioned_ids": sorted(mentioned),
                    "relapse_ids_present": [
                        q for q in (relapses or {}).get(step, []) if q in mentioned
                    ],
                    "instructions_present": present,
                }
            )
        require(stage_ids["analyst" if arm == "official" else arm] == expected, "missing evidence")
        rows.append(
            {
                "cohort": cohort,
                "business": n,
                "arm": arm,
                "round": step,
                "batch": sorted(expected),
                "stage_examples": {k: len(v) for k, v in stage_ids.items()},
                "stage_requests": {
                    stage: [m["request"] for m in messages if m["stage"] == stage]
                    for stage in (("analyst", "merge", "rewrite") if arm == "official" else (arm,))
                },
                "selected": len(selected),
                "trial_relapses": relapses.get(step, []) if relapses is not None else None,
                "messages": messages,
            }
        )
    return rows


def relapse_trace(task, run, losses):
    """Compare observed errors with the next editor history, including numeric task IDs."""
    pool_ids = list(matched.study.base.training(task, "B")["cases"])
    watched = set().union(*losses.values())
    trace = {q: {"answers": [], "later_history": []} for q in sorted(watched)}
    for row in run["receipts"]:
        q = row["case"]
        if row["role"] == "target" and q in watched and not row["probe"]:
            ref = task["cases"][q]["expected_answer"]
            _, passed = grade(row["content"], ref)
            trace[q]["answers"].append(
                {
                    "step": row["step"],
                    "request": row["n"],
                    "wrong_fields": sorted(k for k in json.loads(ref) if "/" + k not in passed),
                }
            )
        if row["role"] != "optimizer" or row["step"] <= 1:
            continue
        text = "\n".join(m["content"] for m in row["editor_input"]["messages"])
        for case, lists in history_fields(text, pool_ids).items():
            if case in losses[row["step"] - 1]:
                trace[case]["later_history"].extend(
                    {"step": row["step"], "request": row["n"], "listed_fields": fields}
                    for fields in lists
                )
    return trace


def matched_audit(record, plan, panels):
    require(digest(record) == plan["source"], "matched archive drift")
    archive = load(pool.SOURCE / "summary.json")["businesses"]
    rows, inputs, pairs, traces = [], [], {}, {}
    for n, task in record["plan"]["tasks"].items():
        for arm in pool.ARMS:
            run = record["results"][n][arm]
            matched.check_inputs(task, arm, run, record["frozen"][n])
            stored = archive[n]["arms"][arm]
            steps = replay_arm(task, run, stored)
            repairs = set()
            losses = {}
            for s, dev in zip(steps, stored["development_deltas"], strict=True):
                losses[s["round"]] = sorted(repairs.intersection(dev["regressed"]))
                if s["retained"] == s["round"] and s["parent"] is None:
                    repairs = set(dev["fixed"])
            if any(losses.values()):
                traces[n + "-" + arm] = relapse_trace(task, run, losses)
            traced = feedback("matched", n, task, arm, run, losses)
            for entry, dev in zip(traced, stored["development_deltas"], strict=True):
                entry["dev_fixed"] = sorted(dev["fixed"])
                entry["dev_regressed"] = sorted(dev["regressed"])
            inputs.extend(traced)
            comparisons, pairs[n + "-" + arm] = compare_arm(plan, panels[n], record, n, arm)
            rows.extend(comparisons)
    return rows, pairs, inputs, traces


def coverage(arm, run, task):
    """Distinguish GEPA pool admission from final recommendation, and skipped edits."""
    if arm in v3.v.WIDTHS:
        val = run["validation"]["candidates"]
        for s in run["rounds"]:
            for key in s["proposals"]:
                yield (
                    s["number"],
                    key,
                    s["decisions"][key],
                    run["drafts"][key]["body"],
                    run["drafts"][s["parent"]]["body"],
                    val[s["parent"]]["passed"],
                    val.get(key, {}).get("passed"),
                )
        return
    gates = {
        i: (action, *[sum(h for h, _ in part) for part in pair])
        for i, pair, action in matched.gate_pairs(task, arm, run)
    }
    for i in range(1, 5):
        key = i if arm == "direct" else run["trace"]["attempts"][i - 1].get("candidate_id")
        if key is None:
            yield i, None, "skip_no_rewrite", None, None, None, None
        else:
            action, before, hits = gates[i]
            parent = (
                run["steps"][i - 1]["parent"]
                if arm == "direct"
                else run["trace"]["attempts"][i - 1]["parent_candidate_id"]
            )
            source = task["seed"] if parent is None else run["versions"][str(parent)]
            yield i, key, action, run["versions"][str(key)], source, before, hits


def v3_audit(record):
    checked = v3.assess(record)
    require(digest(checked) == digest(load(v3.v.ARCHIVE / "summary.json")), "V3 archive drift")
    rows, inputs = [], []
    for n, task in record["plan"]["tasks"].items():
        frozen = record["frozen"][n]
        group = checked["businesses"][n]
        panels = observations(group["observations"])
        # Only identical frozen bodies can share scores. Unseen drafts have no panel.
        owners = {text: group["aliases"].get(label, label) for label, text in frozen.items()}
        for arm in v3.v.ARMS:
            run = record["results"][n][arm]
            inputs.extend(feedback("v3", n, task, arm, run))
            for step, key, decision, body, parent, before, hits in coverage(arm, run, task):
                aliases = [k for k, t in frozen.items() if body == t]
                proposal = owners.get(body, digest(body)) if body is not None else None
                rows.append(
                    {
                        "business": n,
                        "arm": arm,
                        "round": step,
                        "candidate": key,
                        "action": decision,
                        "parent_validation": before,
                        "validation": hits,
                        "digest": digest(body) if body is not None else None,
                        "parent_digest": digest(parent) if parent is not None else None,
                        "attribution": three_version(
                            panels,
                            owners[task["seed"]],
                            owners.get(parent, digest(parent)),
                            proposal,
                            None,
                            questions=len(group["plan"]["cases"]),
                            repeats=record["plan"]["repeats"],
                        ),
                        "changed": body != parent if body is not None else None,
                        "recommended": body == frozen[arm + "-final"] if body is not None else None,
                        "tested_as": aliases,
                        "evidence": "skipped"
                        if body is None
                        else ("measured" if aliases else "unknown"),
                    }
                )
    return rows, inputs


def audit():
    plan = pool.plan()
    panels = diagnostic_panels(plan, receipts(pool.ARCHIVE))
    source, archive = receipts(pool.SOURCE), receipts(v3.v.ARCHIVE)
    rows, pairs, inputs, traces = matched_audit(source, plan, panels)
    coverage_rows, v3_inputs = v3_audit(archive)
    return {
        "baselines": {
            "matched": archive_baselines(source, pool.ARMS),
            "v3": archive_baselines(archive, v3.v.ARMS),
        },
        "relapse_evidence": traces,
        "matched": rows,
        "pairs": pairs,
        "v3": coverage_rows,
        "feedback": inputs + v3_inputs,
    }


def export(folder, report):
    folder.mkdir(parents=True, exist_ok=False)
    write(folder / "audit.json", report)
    rows = [
        [
            "business",
            "proposal",
            "body_alias",
            "parent",
            "action",
            "val_parent",
            "val_hits",
            "val_fixed",
            "val_harmed",
            "parent_hits",
            "hits",
            "fixed",
            "harmed",
            "lost_fields",
            "net_repeat1",
            "net_repeat2",
            "net_panel_A",
            "net_panel_B",
            "net_vs_seed",
            "net_vs_first",
            "net_vs_r2",
            "net_vs_final",
            "clean_vs_seed",
            *ATTRIBUTION_COLUMNS,
        ]
    ]
    for r in report["matched"]:
        d = r["vs"]["parent"]
        rows.append(
            [
                r["business"],
                r["proposal"],
                r["key"],
                r["parent"],
                r["action"],
                r["before"],
                r["validation"],
                ",".join(r["validation_fixed"]),
                ",".join(r["validation_harmed"]),
                r["parent_hits"],
                r["hits"],
                len(d["fixed"]),
                len(d["harmed"]),
                d["lost_fields"],
                *d["by_repeat"],
                *d["by_panel"],
                *[r["vs"][k]["net"] for k in ("seed", "first", "r2", "final")],
                r["vs"]["seed"]["clean"],
                *[r.get("attribution", {}).get(k) for k in ATTRIBUTION_COLUMNS],
            ]
        )
    matched.table(folder / "selection.tsv", rows)
    columns = [k for k in report["v3"][0] if k != "attribution"]
    matched.table(
        folder / "v3.tsv",
        [
            [*columns, *ATTRIBUTION_COLUMNS],
            *[
                [",".join(row[k]) if k == "tested_as" else row[k] for k in columns]
                + [row.get("attribution", {}).get(k) for k in ATTRIBUTION_COLUMNS]
                for row in report["v3"]
            ],
        ],
    )
    calls = [
        [
            "cohort",
            "business",
            "arm",
            "round",
            "request",
            "stage",
            "full_questions",
            "history_section",
            "selected_instructions",
            "instructions_in_rewrite",
            "trial_relapses",
            "relapse_ids_in_request",
            "reflection",
            "response_issue",
            "mentioned_ids",
            "history_fields",
            "instruction_matches",
            "trajectory_checks",
        ]
    ]
    for r in report["feedback"]:
        for m in r["messages"]:
            calls.append(
                [
                    r["cohort"],
                    r["business"],
                    r["arm"],
                    r["round"],
                    m["request"],
                    m["stage"],
                    ",".join(m["examples"]),
                    m["history"],
                    r["selected"],
                    m["instructions_present"],
                    ",".join(r["trial_relapses"])
                    if r["trial_relapses"] is not None
                    else "unassessed",
                    ",".join(m["relapse_ids_present"]),
                    m.get("reflection"),
                    m.get("response_issue"),
                    ",".join(m.get("mentioned_ids", [])),
                    json.dumps(m.get("history_fields"), ensure_ascii=False),
                    json.dumps([i["matching_requests"] for i in m["instruction_inputs"]])
                    if m.get("instruction_inputs") is not None
                    else "unassessed",
                    json.dumps(m.get("trajectory_checks"), ensure_ascii=False),
                ]
            )
    matched.table(folder / "feedback.tsv", calls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    export(parser.parse_args().output, audit())
