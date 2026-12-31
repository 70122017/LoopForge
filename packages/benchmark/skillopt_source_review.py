"""Trace selected rewrite suggestions and recheck fixed validation pairs offline.

Never replace a historical parent. The alternative gate calls only see the
original validation aggregates. No training or test-set execution is performed.
"""

import csv
import gzip
import json
import subprocess
import sys
import tempfile

from packages.benchmark.materials import digest
from packages.benchmark.rotating_retention import audit as trace_trials
from packages.benchmark.skillopt_retrospective import ROOT, SERIES, check, compare, validation
from packages.optimizers.skillopt_retention import sha
from packages.optimizers.skillopt_runtime import worker_args

OUT = ROOT / "2026-12-28/skillopt-source-review"
# Keep package imports isolated just like the real worker. Compare each
# archived decision with its own parent, including the parent's soft score.
GATE_CODE = """
import sys,json
if len(sys.argv)>1:
    sys.path.insert(0,sys.argv[1])
from skillopt.evaluation.gate import evaluate_gate,select_gate_score
from skillopt.utils.scoring import compute_score

def decide(pair):
    (h,s),(x,y)=[compute_score([dict(hard=a,soft=b) for a,b in samples]) for samples in pair]
    results={}
    for m in ['hard','mixed','soft']:
        start=select_gate_score(h,s,m,0.5)
        end=select_gate_score(x,y,m,0.5)
        action=evaluate_gate('draft',x,'parent',start,'parent',start,0,1,
                              cand_soft=y,metric=m,mixed_weight=0.5).action
        results[m]=action
        if start!=end and abs(end-start)<1e-12:
            results[m+'_float_tie']=True
    return results
print(json.dumps([decide(pair) for pair in json.load(sys.stdin)]))
"""


def evaluate(pairs, pinned):
    with tempfile.TemporaryDirectory() as directory:
        args = [worker_args(directory, True)[2]] if pinned else []
        return json.loads(
            subprocess.run(
                [sys.executable, "-I", "-c", GATE_CODE, *args],
                input=json.dumps(pairs),
                text=True,
                capture_output=True,
                check=True,
            ).stdout
        )


def exact_repeats(run, step, task, final):
    # Shared step-one calls have two logical records, count actual pairs only once.
    from packages.benchmark.rotating_review import grade

    rows = [
        r
        for r in run["receipts"]
        if r["role"] == "target"
        and r["case"].startswith("D")
        and r["step"] == step["round"]
        and r["system_sha"] == digest(final)
    ]
    official = {r["case"]: r for r in rows if not r["probe"]}
    check(len([r for r in rows if r["probe"]]) == 16, "missing paired trial questions")
    report = []
    for r in rows:
        if not r["probe"]:
            continue
        other = official[r["case"]]
        check(
            r["n"] < other["n"] and r["model"] == other["model"], "repeat order or model mismatch"
        )
        check(r["request_sha256"] == other["request_sha256"], "different request")
        check(r["shared"] == other["shared"], "partial duplicate")
        if other["shared"]:
            continue
        b, c = (grade(task, x) for x in (r, other))
        report.append(
            {
                "case": r["case"],
                "probe_n": r["n"],
                "formal_n": other["n"],
                "request_sha256": r["request_sha256"],
                "before": int(b["ok"]),
                "after": int(c["ok"]),
                "changed_fields": sorted(
                    f for f in set(b["checks"]) ^ set(c["checks"]) if f.startswith("/")
                ),
            }
        )
    return report


def repair_trace(step, trial, final):
    v = step["verification"]
    indices = step["ranking"]["selected_indices"]
    pool = []
    for ref in v["pool_evidence"]:
        item = v[ref["source"]][ref["trial"] - 1]
        check(item["proposal"] == step["merged_suggestions"][ref["index"]], "index drift")
        pool.append(item)
    selected = [pool[i] for i in indices]
    check([x["proposal"] for x in selected] == step["selected_suggestions"], "selection drift")
    check(all(x.get("development") for x in selected), "unmeasured selection")
    missing = sum(not x.get("development") for x in v["trials"] + pool)

    def fixed(rows):
        return {k for x in rows if x.get("development") for k in x["development"]["fixed"]}

    raw, merged, picked, actual = map(fixed, (v["trials"], pool, selected, [v["merged"]]))
    lost = {x for x in trial["not_preserved"] if x.endswith("$")}
    check(len(picked - actual) == len(lost), "loss drift")
    check(
        trial["matches_selected_trial"] == any(x["draft"] == final for x in selected),
        "draft mismatch",
    )
    only = selected[0]["development"] if len(selected) == 1 else None
    return {
        "single_trial_correct": only["correct"] if only else "",
        "formal_correct": v["merged"]["development"]["correct"],
        "unmeasured": missing,
        "pool": len(pool),
        "selected": len(indices),
        "ranking": step["ranking"]["mode"],
        "same_body": any(sha(x["draft"]) == step["rewrite"]["candidate_sha256"] for x in selected),
        "same_final": trial["matches_selected_trial"],
        "raw_fixed": len(raw),
        "pool_fixed": len(merged),
        "selected_fixed": len(picked),
        "kept": len(picked & actual),
        "new_fixed": len(actual - picked),
        "raw_only_missing": len(raw - merged - actual),
        "unselected_missing": len(merged - picked - actual),
        "selected_missing": len(picked - actual),
        "actual_fixed": len(actual),
        "focus_hurt": len(v["merged"]["development"]["regressed"]),
        "earlier_hurt": sum(x.endswith("$") for x in trial["older_losses"]),
        "earlier_fields_lost": sum(not x.endswith("$") for x in trial["older_losses"]),
        "lost_prior_repair": sum(
            x.endswith("$")
            for x in set(trial["prior_repairs_missing_after"])
            - set(trial["prior_repairs_missing_on_entry"])
        ),
        "trial_risk_unseen": sum(x.endswith("$") for x in trial["unseen_in_selected_trials"]),
    }


def review():
    steps = []
    identical = []
    for study in SERIES["transfer"]:
        (file,) = ROOT.glob(f"*/{study}/receipts.json.gz")
        with gzip.open(file, "rt") as stream:
            record = json.load(stream)
        group = []
        pairs = []
        for task, results in record["results"].items():
            spec = record["plan"]["tasks"][task]
            for arm, run in results.get("search", results).items():
                if not isinstance(run, dict) or "trace" not in run:
                    continue
                trace = run["trace"]
                steps_in_run = trace["attempts"]
                graded = validation(spec, run)
                batches = {}
                for b in trace["batches"]:
                    if b["partition"] != "validation":
                        continue
                    cid = b["candidate_id"]
                    # These two tasks have five JSON leaves per question.
                    scores = [(int(ok), len(fields) / 5) for ok, fields in graded[cid].values()]
                    check(
                        len(scores) == 12
                        and all(
                            len(json.loads(spec["cases"][k]["expected_answer"])) == 5
                            for k in graded[cid]
                        ),
                        "unexpected task",
                    )
                    if "soft_scores" in b:
                        check([x[1] for x in scores] == b["soft_scores"], "field score mismatch")
                    batches[cid] = scores
                enhanced = "verification" in steps_in_run[0]
                trials = (
                    trace_trials(spec, run, "B" if "train_batch" in steps_in_run[0] else "A")
                    if enhanced
                    else [None] * len(steps_in_run)
                )
                parent = None
                for a, trial in zip(steps_in_run, trials, strict=True):
                    cid = a["candidate_id"]
                    final = run["versions"][str(cid)]
                    check(a["parent_candidate_id"] == parent, "wrong accepted parent")
                    pairs.append([batches[parent], batches[cid]])
                    label = {"study": study, "task": task, "arm": arm, "step": a["round"]}
                    delta = compare(graded[parent], graded[cid])
                    row = dict(
                        **label,
                        has_soft="soft_scores" in trace["batches"][0],
                        upstream=a["upstream_action"],
                        **delta,
                    )
                    row["field_net"] = sum(len(x[1]) for x in graded[cid].values()) - sum(
                        len(x[1]) for x in graded[parent].values()
                    )
                    if trial is not None:
                        row.update(repair_trace(a, trial, final))
                        if row["same_final"]:
                            repeated = exact_repeats(run, a, spec, final)
                            identical.extend({**label, **x} for x in repeated)
                    check(
                        (a["decision"] == "accepted") == (a["upstream_action"] != "reject"),
                        "website divergence",
                    )
                    if a["decision"] == "accepted":
                        parent = cid
                    group.append(row)
                check(parent == run["retained"], "last accepted mismatch")
        for row, calls in zip(group, evaluate(pairs, study == "appendix-skill-01"), strict=True):
            check(row["upstream"] == calls["hard"], "upstream gate mismatch")
            row.update(calls)
            steps.append(row)
    return steps, identical


if __name__ == "__main__":
    steps, repeats = review()
    OUT.mkdir(exist_ok=True, parents=True)
    with (OUT / "steps.tsv").open("w", encoding="utf-8-sig", newline="") as stream:
        table = csv.DictWriter(
            stream,
            fieldnames=list(dict.fromkeys(k for r in steps for k in r)),
            delimiter="\t",
            lineterminator="\n",
        )
        table.writeheader()
        table.writerows(steps)
    (OUT / "identical.json").write_text(json.dumps(repeats, indent=2, ensure_ascii=False) + "\n")
    print(len(steps), len(repeats))
