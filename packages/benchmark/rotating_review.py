"""Offline-only paired audit. A/B may have different trial IDs; join on original task IDs."""

import csv
import difflib
import gzip
import json
import re
from collections import defaultdict

from packages.benchmark import paired_review as prior
from packages.benchmark import rotating_study as study
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import require, write


def collect(root, arms="AB"):
    plan = load(root / "plan.json")
    return {
        "plan": plan,
        "elapsed_seconds": round(
            max((root / n / "test/test.json").stat().st_mtime for n in plan["tasks"])
            - (root / "plan.json").stat().st_mtime,
            2,
        ),
        "frozen": load(root / "freeze.json"),
        "results": {
            n: {
                **{a: load(root / n / a / "search.json") for a in arms},
                "test": load(root / n / "test/test.json"),
            }
            for n in plan["tasks"]
        },
    }


def grade(task, row):
    return study.site.score(study.site.GRADER, task["cases"][row["case"]], row["content"])


def recurrence(states):
    fields = prior.relapse(states)
    correct = [{k for k, v in s.items() if v["ok"]} for s in states]
    fixed = set()
    observed = set()
    relapsed = set()
    for i in range(1, len(correct)):
        observed.update(fixed)
        relapsed.update(fixed - correct[i])
        fixed.update(correct[i] - correct[i - 1])
    return {
        "fields": fields,
        "whole": {"observed_repairs": len(observed), "relapsed": sorted(relapsed)},
    }


def common(scores):
    return {k: v for k, v in scores.items() if k.startswith("D") and int(k[1:]) <= 16}


def calendar_sensitivity(task, frozen, scored):
    """Post-hoc check only. Do not change the original grades, gate or delivery."""
    invalid = [
        k
        for k, c in task["cases"].items()
        if re.search(r"(?<!\d)(?:0|3[2-9]|[4-9]\d)[日号]", c["question"])
    ]
    clean = {
        label: {k: v for k, v in scored[digest(text)].items() if k not in invalid}
        for label, text in frozen.items()
    }
    return {
        "invalid": invalid,
        "holdout_size": len(clean["original"]),
        "vs_original": {k: prior.compare(clean["original"], v) for k, v in clean.items()},
        "later": {
            a: prior.compare(clean[a + "-first"], clean[a + "-final"])
            for a in "AB"
            if a + "-first" in clean
        },
    }


def probes(tr, rows, ordered):
    trial_rows = iter(r for r in rows if r["probe"] and not r.get("observation"))
    out = []
    for step in tr["attempts"]:
        part = step.get("verification")
        if not part:
            continue
        keys = ordered[step["round"] - 1]
        trials = part["trials"] + part.get("pool_trials", [])
        measured = [t for t in trials if t["status"] == "measured"]
        for trial in measured:
            answers = [next(trial_rows) for _ in keys]
            require(
                all(
                    r["role"] == "target" and r["system_sha"] == digest(trial["draft"])
                    for r in answers
                )
                and {r["case"]: r["content"] for r in answers}
                == dict(zip(keys, trial["answers"], strict=True)),
                "trial mismatch",
            )
        out.append(
            {
                "step": step["round"],
                "raw": len(part["trials"]),
                "new": len(part.get("pool_trials", [])),
                "measured": len(measured),
            }
        )
    require(next(trial_rows, None) is None, "extra trial")
    return out


def review_path(n, t, a, r, *, update_mode="rewrite_from_suggestions", verify_suggestions=True):
    accepted = study.check(n, a, r, update_mode=update_mode, verify_suggestions=verify_suggestions)
    tr = r["trace"]
    rows = r["receipts"]
    usage = prior.usage(rows, r["retries"])
    if "recovery" in r:
        resume = r["recovery"]
        cutoff = resume["verified_prefix"]
        failed = resume["unconfirmed"]
        require(
            cutoff + 1 == r["retries"][0]["before"] == rows[cutoff]["n"]
            and failed["request_sha256"] == rows[cutoff]["request_sha256"]
            and failed["reserved_micro_cny"] == r["retries"][0]["reserve"]
            and failed["arm"] == a
            and failed["role"] == rows[cutoff]["role"],
            "recovery drift",
        )
    pool = list(study.training(t, a)["cases"])
    batches = [
        [pool[i] for i in batch] for batch in (study.batches() if a == "B" else [range(16)] * 4)
    ]
    require(batches[0] == [f"D{i:02}" for i in range(1, 17)], "wrong first batch")
    probe_log = probes(tr, rows, batches)
    before = iter(row for row in rows if row["role"] == "target" and not row["probe"])
    by_execution = {}
    candidates = defaultdict(dict)
    seed = {}
    for b in tr["batches"]:
        data = [next(before) for _ in b["scores"]]
        keys = [pool[i - 1] for i in b["case_ids"]]
        require(keys == [x["case"] for x in data], "wrong cases")
        vals = {x["case"]: grade(t, x) for x in data}
        require([v["ok"] for v in vals.values()] == b["scores"], "incorrect grade")
        by_execution.update(zip(b["execution_ids"], keys, strict=True))
        cid = b["candidate_id"]
        if (
            cid is not None
            and cid == tr["attempts"][b["round"] - 1].get("candidate_id")
            and all(x["system_sha"] == digest(r["versions"][str(cid)]) for x in data)
        ):
            candidates[cid].update(vals)
        if (
            cid is None
            and b["round"] < 2
            and all(x["system_sha"] == digest(t["seed"]) for x in data)
        ):
            seed.update(vals)
    require(next(before, None) is None and len(seed) == 28, "incomplete seed or extra targets")
    states = [seed]
    retained = None
    rounds = []
    seen = set()
    for step, keys in zip(tr["attempts"], batches, strict=True):
        seen.update(keys)
        require(
            [by_execution[k] for k in step["development_execution_ids"]] == keys, "reflection drift"
        )
        require(step["parent_candidate_id"] == retained, "parent drift")
        cid = step.get("candidate_id")
        info = {
            "round": step["round"],
            "parent": retained,
            "candidate": cid,
            "decision": step["decision"],
            "reflection": keys,
        }
        if cid is not None:
            candidate = candidates[cid]
            require(
                set(candidate) == seen | {f"V{i:02}" for i in range(1, 13)}, "candidate coverage"
            )
            info["scores"] = prior.counts(candidate)
            info["focus_correct"] = sum(candidate[k]["ok"] for k in keys)
            info["common_correct"] = sum(x["ok"] for x in common(candidate).values())
            info["previous_repairs_lost"] = {}
            info["vs_retained_parent"] = {}
            info["vs_original"] = {}
            final = candidates[r["retained"]] if r["retained"] is not None else seed
            for key, f in (("D", common), ("V", lambda s: prior.subset(s, "V"))):
                info["vs_retained_parent"][key] = prior.training_delta(
                    f(states[-1]), f(candidate), f(final)
                )
                info["vs_original"][key] = prior.training_delta(f(seed), f(candidate), f(final))
                info["previous_repairs_lost"][key] = recurrence(
                    [f(seed), f(states[-1]), f(candidate)]
                )
            if a == "B":
                history = step["cross_batch"]
                old = [pool[i - 1] for i in history["case_ids"]]
                require(set(old) == seen - set(keys), "past coverage")
                comparison = history["vs_working"]
                info["prior_batches"] = {
                    "observed": len(old),
                    "fixed": [pool[i - 1] for i in comparison["fixed"]],
                    "regressed": [pool[i - 1] for i in comparison["regressed"]],
                    "lost": {
                        pool[item["case_id"] - 1]: item["fields"]
                        for item in comparison["lost_checks"]
                    },
                    "final_retained": {
                        label: [pool[i - 1] + field for i, field in values]
                        for label, values in history.get("final_retained", {}).items()
                    },
                }
            v = prior.counts(states[-1])["V"]
            require((info["scores"]["V"] > v) == (step["decision"] == "accepted"), "gate drift")
            if step["decision"] == "accepted":
                retained = cid
                states.append(candidate)
        else:
            require(step["decision"] != "accepted", "unscored acceptance")
        info["retained"] = retained
        rounds.append(info)
    require(retained == r["retained"], "retained mismatch")
    return {
        "usage": usage,
        "recovery": r.get("recovery"),
        "training": rounds,
        "accepted": accepted,
        "probes": probe_log,
        "seed": prior.counts(seed),
        "stop": r["stop"],
        "recurrence": {
            "D": recurrence([common(x) for x in states]),
            "V": recurrence([prior.subset(x, "V") for x in states]),
        },
    }


def assess(record):
    require(record["plan"] == study.plan(), "protocol drift")
    usages = []
    groups = {}
    for n, t in record["plan"]["tasks"].items():
        group = record["results"][n]
        frozen = record["frozen"][n]
        locked = group["test"]
        scored = defaultdict(dict)
        for row in locked["receipts"]:
            k = row["case"]
            text = row["system_sha"]
            require(
                k.startswith("T") and k not in scored[text] and not row["shared"], "invalid holdout"
            )
            scored[text][k] = grade(t, row)
        require(
            frozen["original"] == t["seed"]
            and scored == locked["rows"]
            and set(scored) == set(map(digest, frozen.values()))
            and all(len(x) == 32 for x in scored.values()),
            "holdout mismatch",
        )
        u = prior.usage(locked["receipts"], [])
        require(u["requests"] <= 160 and u["micro"] <= 1500000, "test limit")
        usages.append(u)
        seed = scored[digest(t["seed"])]
        arms = {}
        finals = {}
        for a in "AB":
            data = group[a]
            for i, x in enumerate(data["receipts"]):
                require(x["shared"] == (i < 28 and a == "A"), "unplanned reuse")
                if i < 28:
                    ref = group["B"]["receipts"][i]
                    require(
                        x["request_sha256"] == ref["request_sha256"]
                        and x["content"] == ref["content"],
                        "different baseline",
                    )
            report = arms[a] = review_path(n, t, a, data)
            usages.append(report["usage"])
            ids = report["accepted"]
            require(
                frozen[a + "-final"] == (data["versions"][str(ids[-1])] if ids else t["seed"]),
                "wrong final",
            )
            final = finals[a] = scored[digest(frozen[a + "-final"])]
            report.update(final=prior.compare(seed, final))
            if ids:
                require(frozen[a + "-first"] == data["versions"][str(ids[0])], "wrong first")
                first = scored[digest(frozen[a + "-first"])]
                report.update(first=prior.compare(seed, first), later=prior.compare(first, final))
                if frozen[a + "-first"] != frozen[a + "-final"]:
                    report["holdout_recurrence"] = recurrence([seed, first, final])
        groups[n] = {
            "test_usage": u,
            "arms": arms,
            "B_vs_A": prior.compare(finals["A"], finals["B"]),
            "seed": prior.compare(seed, seed),
        }
        if n == "airing":
            groups[n]["calendar_sensitivity"] = calendar_sensitivity(t, frozen, scored)
    total = {
        k: sum(u[k] for u in usages)
        for k in ("requests", "micro", "tokens", "cached", "retries", "target", "optimizer")
    }
    require(total["requests"] <= 9120 and total["micro"] <= 31000000, "overall budget")
    return {"businesses": groups, "total": total, "elapsed_seconds": record["elapsed_seconds"]}


def export(record, out):
    pairs = [
        (x, y) for a in "AB" for x, y in (("original", a + "-first"), (a + "-first", a + "-final"))
    ]
    return save_review(record, out, assess(record), pairs)


def save_review(record, out, result, pairs):
    raw = json.dumps(record, ensure_ascii=False)
    require(not study.site.UNSAFE.search(raw), "sensitive data")
    out.mkdir(exist_ok=False, parents=True)
    write(out / "summary.json", result)
    write(out / "frozen.json", record["frozen"])
    (out / "receipts.json.gz").write_bytes(gzip.compress(raw.encode(), mtime=0))
    with (out / "paired.tsv").open("w", encoding="utf-8-sig", newline="") as f:
        table = csv.writer(f, delimiter="\t")
        table.writerow(["业务", "题号", "版本", "正确", "错误字段", "题面", "参考", "实际"])
        for n, group in record["results"].items():
            for k, c in record["plan"]["tasks"][n]["cases"].items():
                if k.startswith("T"):
                    for label, text in record["frozen"][n].items():
                        row = group["test"]["rows"][digest(text)][k]
                        table.writerow(
                            [
                                n,
                                k,
                                label,
                                row["ok"],
                                ",".join(row["wrong"]),
                                c["question"],
                                c["expected_answer"],
                                row["actual"],
                            ]
                        )
    with (out / "frozen.diff").open("w", encoding="utf-8") as stream:
        for n, texts in record["frozen"].items():
            for x, y in pairs:
                if y not in texts or x not in texts:
                    continue
                for line in difflib.unified_diff(
                    texts[x].splitlines(),
                    texts[y].splitlines(),
                    n + "/" + x,
                    n + "/" + y,
                    lineterm="",
                ):
                    print(line, file=stream)
    return result


if __name__ == "__main__":
    if study.ARCHIVE.exists():
        record = json.loads(gzip.decompress((study.ARCHIVE / "receipts.json.gz").read_bytes()))
        result = assess(record)
        require(result == load(study.ARCHIVE / "summary.json"), "audit drift")
        require(record["frozen"] == load(study.ARCHIVE / "frozen.json"), "texts drift")
    else:
        result = export(collect(study.OUT), study.ARCHIVE)
    print(canonical(result["total"]))
