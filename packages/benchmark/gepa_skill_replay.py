"""Read-only candidate diagnosis. No search, reselection or new requests."""

import gzip
import json
from collections import defaultdict

from packages.benchmark import skillopt_candidates as study
from packages.benchmark import skillopt_matched_review as matched
from packages.benchmark.materials import digest
from packages.benchmark.skill_diagnostic_review import group
from packages.evaluation.branch_review import comparable_pairs, contrast, lineage, panel
from packages.evaluation.comparison import (
    Candidate,
    Case,
    Plan,
    TrialKey,
    fingerprint,
    review,
    score_text,
    usage_totals,
)

PLAN_SHA = "dd6666ee6a2d5827a5c94d52ec976c3718d67be8c8d9b302dce9704e0191713f"
RECEIPTS_SHA = "0a70339f5685e77df6f6e84293b0d738f74e42cb3a4ae2058d4ddb173cd79124"


def read(folder, signature):
    with gzip.open(folder / "receipts.json.gz", "rt") as f:
        raw = json.load(f)
    if digest(raw) != signature:
        raise ValueError("archive fingerprint mismatch")
    return raw


def development(source, n, versions, skills, grader):
    task = source["plan"]["tasks"][n]
    runs = source["results"][n]
    evidence = {}
    for arm in study.ARMS:
        run = runs[arm]
        # Historical verifier checks the actual questions, references, parent and error fields.
        matched.check_inputs(task, arm, run, source["frozen"][n])
        batches = matched.study.exposure(matched.study.base.training(task, "B"), arm, run)
        for i, ids in enumerate(batches, 1):
            name = f"{arm}-{i}"
            info = versions[name]
            parent = digest(skills[info["parent"]])
            answers = {}
            for r in run["receipts"]:
                if r["step"] != i:
                    continue
                if r["role"] == "optimizer":
                    break
                if r["case"] in ids and r["system_sha"] == parent:
                    answers[r["case"]] = r["content"]
            if set(answers) != set(ids):
                raise ValueError("missing parent evidence")
            evidence[name] = {
                "method": arm,
                "parent": parent,
                "batch": fingerprint({k: task["cases"][k] for k in ids}),
                "grader": grader,
                "feedback": fingerprint(answers),
                "body": digest(skills[info["key"]]),
            }
    return evidence


def rebuild(spec, result):
    if digest(spec) != PLAN_SHA or len(result["rows"]) != study.LIMIT:
        raise ValueError("wrong historical plan or incomplete archive")
    original = group(spec, result)
    grader = study.runner.site.GRADER
    gsha = fingerprint(grader.model_dump())
    plans, aliases, contracts = {}, {}, {}
    context = {
        "model": study.runner.site.MODEL,
        "tools": [],
        "permissions": [],
        "requests": study.LIMIT,
        "micro_cny": study.CAP,
        "plan_sha": PLAN_SHA,
    }
    for n, texts in spec["skills"].items():
        versions = spec["versions"][n]
        cases = tuple(
            Case(
                n,
                "diagnostic",
                k,
                c["panel"],
                fingerprint(c["question"]),
                fingerprint(c["expected_answer"]),
                gsha,
            )
            for k, c in spec["dev"][n].items()
        )
        drafts = [Candidate("seed", {n: digest(texts["seed"])})]
        for name, v in versions.items():
            drafts.append(Candidate(name, {n: digest(texts[v["key"]])}, v["parent"], v["round"]))
        plans[n], aliases[n] = Plan(cases, tuple(drafts), 2, context).deduplicated()
        if plans[n].ids != tuple(texts) or aliases[n] != {
            k: v["key"] for k, v in versions.items() if k != v["key"]
        }:
            raise ValueError("body ownership drift")
        contracts.update(plans[n].expected())
    observations = defaultdict(list)
    for (rep, n, qid, name, _), r in zip(spec["order"], result["rows"], strict=True):
        if "error" in r:
            raise ValueError("failed historical answer")
        key = TrialKey(n, "diagnostic", qid, rep, name)
        row = score_text(
            key,
            contracts[key],
            grader,
            r["content"],
            spec["dev"][n][qid]["expected_answer"],
            usage={
                "calls": 1,
                "input": r["input"],
                "output": r["output"],
                "micro_cny": r["cost"],
                "seconds": r["elapsed_ms"] / 1000,
            },
        )
        old = original[n, qid, name][rep]
        if row.passed != old["ok"] or row.correct != old["fields"]:
            raise ValueError("P0 differs from archived grader")
        observations[n].append(row)
    return {n: review(p, observations[n]) for n, p in plans.items()}, aliases, gsha


def historical():
    spec = study.plan()
    result = read(study.ARCHIVE, RECEIPTS_SHA)
    source = read(study.SOURCE, study.SOURCE_SHA)
    checks, aliases, gsha = rebuild(spec, result)
    report = {
        "source_sha": study.SOURCE_SHA,
        "plan_sha": PLAN_SHA,
        "receipts_sha": RECEIPTS_SHA,
        "scope": "diagnostic answers only",
        "model": study.runner.site.MODEL,
        "limits": {"calls": study.LIMIT, "micro_cny": study.CAP},
        "usage": usage_totals([r for c in checks.values() for r in c.observations]),
        "elapsed_wall_s": result["elapsed_s"],
        "logical_trials_before_dedup": sum(
            (1 + len(v)) * len(spec["dev"][n]) * 2 for n, v in spec["versions"].items()
        ),
        "cached_input": sum(r["cached"] for r in result["rows"]),
        "businesses": {},
    }
    for n, checked in checks.items():
        scores = panel(checked)
        versions = spec["versions"][n]
        evidence = development(source, n, versions, spec["skills"][n], gsha)
        pairs = comparable_pairs(evidence)
        arms = {}
        for arm in study.ARMS:
            names = [k for k in versions if versions[k]["arm"] == arm]
            paths = {"seed": ["seed"]}
            retained = "seed"
            attempts = {}
            for name in names:
                v = versions[name]
                if v["parent"] != retained:
                    raise ValueError("parent drift")
                if name in aliases[n]:
                    if v["action"].startswith("accept"):
                        raise ValueError("unexpected accepted alias")
                    continue
                paths[name] = paths[retained] + [name]
                attempts[name] = lineage(scores, paths[name])
                if v["action"].startswith("accept"):
                    retained = name
            if retained != versions[names[-1]]["retained"]:
                raise ValueError("retention drift")
            arms[arm] = {
                "descriptive_vs_seed": contrast(scores, "seed", list(attempts)),
                "retained": lineage(scores, paths[retained]),
                "attempts": attempts,
            }
        report["businesses"][n] = {
            "p0": checked.summary(),
            "aliases": aliases[n],
            "versions": versions,
            "usage_by_body": {k: usage_totals(rows.values()) for k, rows in scores.items()},
            "generation_evidence": evidence,
            "pairs": pairs,
            "arms": arms,
            "all_bodies_always_wrong": sorted(
                qid
                for qid in spec["dev"][n]
                if not any(rows[qid, rep].passed for rows in scores.values() for rep in (1, 2))
            ),
            "eligible_multicandidate_pairs": sum(p["eligible"] for p in pairs),
            "same_parent_batch_grader": [
                contrast(scores, versions[a]["parent"], [a, b])
                for p in pairs
                for a, b in [p["pair"]]
                if set(p["differences"]) <= {"method", "feedback"}
            ],
        }
    return report
