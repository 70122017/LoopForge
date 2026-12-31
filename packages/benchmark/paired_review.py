"""Re-score the three arms without network, preserving official selections."""

import csv
import difflib
import gzip
import itertools
import json
from collections import defaultdict

from packages.benchmark import paired_study as study
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import require, write

site = study.site


def collect(root):
    spec = load(root / "plan.json")
    require(spec == study.plan(), "experiment specification drift")
    return {
        "elapsed_seconds": round(
            max((root / n / "test/test.json").stat().st_mtime for n in spec["tasks"])
            - (root / "plan.json").stat().st_mtime,
            2,
        ),
        "plan": spec,
        "frozen": load(root / "freeze.json"),
        "results": {
            n: {
                **{a: load(root / n / a / "search.json") for a in study.ARMS},
                "test": load(root / n / "test/test.json"),
            }
            for n in spec["tasks"]
        },
    }


def usage(rows, retries):
    active = [r for r in rows if not r["shared"]]
    for r in rows:
        require(
            r["model"] == site.MODEL
            and r["cost"]
            == 2 * r["input"]
            + 8 * r["output"]
            + sum(t["reserve"] for t in retries if t["before"] == r["n"]),
            "billing mismatch",
        )
    return {
        "logical": len(rows) + len(retries),
        "requests": len(active) + len(retries),
        "micro": sum(r["cost"] for r in active),
        "cap_micro": sum(r["cost"] for r in rows),
        "target": sum(r["role"] == "target" for r in active),
        "optimizer": sum(r["role"] == "optimizer" for r in active),
        "retries": len(retries),
        "tokens": sum(r["input"] + r["output"] for r in active),
        "cached": sum(r["cached"] for r in active),
        "call_ms": sum(r["elapsed_ms"] for r in active),
    }


def subset(s, p):
    return {k: v for k, v in s.items() if k.startswith(p)}


def counts(s):
    return {p: sum(v["ok"] for v in subset(s, p).values()) for p in ("D", "V")}


def compare(left, right):
    diff = site.changes(left, right, size=len(left))
    diff["before"] = sum(v["ok"] for v in left.values())
    diff["net"] = diff["correct"] - diff["before"]
    diff["field_correct"] = sum(f.startswith("/") for v in right.values() for f in v["checks"])
    diff["pass"] = diff["net"] > 0 and not (diff["regressed"] or diff["lost"])
    return diff


def relapse(snapshots):
    """Unique corrected items/fields with at least one later observation. No replay-as-success."""
    fixed = set()
    opportunities = set()
    relapsed = set()

    def good(p):
        return {k + f for k, r in p.items() for f in r["checks"] if f.startswith("/")}

    for before, after in itertools.pairwise(snapshots):
        old, new = good(before), good(after)
        opportunities.update(fixed)
        relapsed.update(fixed - new)
        fixed.update(new - old)
    return {"observed_repairs": len(opportunities), "relapsed": sorted(relapsed)}


def training_delta(left, right, final):
    delta = compare(left, right)
    delta["recovered_by_final"] = [
        k + "/" + f
        for k, fields in delta["lost"].items()
        for f in fields
        if "/" + f in final[k]["checks"]
    ]
    return delta


def audit_probes(arm):
    rows = iter(r for r in arm["receipts"] if r["probe"])
    summary = []
    for step in arm["trace"]["attempts"]:
        q = step.get("verification")
        if not q:
            continue
        trials = [*q["trials"], *q.get("pool_trials", [])]
        measured = [t for t in trials if t["status"] == "measured"]
        for t in measured:
            batch = [next(rows) for _ in range(16)]
            require(
                all(r["role"] == "target" and r["system_sha"] == digest(t["draft"]) for r in batch)
                and {r["case"]: r["content"] for r in batch}
                == {f"D{i:02}": answer for i, answer in enumerate(t["answers"], 1)},
                "trial answer mismatch",
            )
        summary.append(
            {
                "raw": len(q["trials"]),
                "merged_new": len(q.get("pool_trials", [])),
                "measured": len(measured),
                "completed": q.get("pool_complete", False),
                "stages": [z["stage"] for z in step.get("decision_inputs", [])],
            }
        )
    require(next(rows, None) is None, "extra trial answers")
    return summary


def path(p, r, a, *, prefix=study.PREFIX):
    seed = study.grade(p, r["receipts"][:prefix])
    scores = {None: seed}
    require(len(seed) == prefix and set(seed) == set(p["cases"]), "bad seed")
    if a == "A":
        seen = {p["seed"]: seed}
        entries = iter(r["receipts"][prefix:])
        for n, step in enumerate(r["steps"], 1):
            row = next(entries)
            text = r["versions"][str(n)]
            require(
                row["role"] == "optimizer" and json.loads(row["content"])["prompt"].strip() == text,
                "bad editor",
            )
            if text not in seen:
                batch = [next(entries) for _ in range(prefix)]
                require(all(q["system_sha"] == digest(text) for q in batch), "direct wrong draft")
                seen[text] = study.grade(p, batch)
            scores[n] = seen[text]
            require(
                scores[n] == r["scores"][str(n)] and len(scores[n]) == prefix, "direct score drift"
            )
        require(next(entries, None) is None, "extra direct answer")
        steps = [(s["round"], s["round"], s["decision"]) for s in r["steps"]]
    else:
        tr = r["trace"]
        require(
            tr["training_complete"] and tr["selection"] == "skillopt.evaluate_gate:hard", "gate"
        )
        rows = iter(t for t in r["receipts"] if t["role"] == "target" and not t["probe"])
        for b in tr["batches"]:
            batch = [next(rows) for _ in b["scores"]]
            scored = study.grade(p, batch)
            require(
                [x["ok"] for x in scored.values()] == b["scores"]
                and [list(p["cases"])[i - 1] for i in b["case_ids"]] == list(scored),
                "incorrect scoring",
            )
            cid = b["candidate_id"]
            if cid and all(row["system_sha"] == digest(r["versions"][str(cid)]) for row in batch):
                scores.setdefault(cid, {}).update(scored)
        require(next(rows, None) is None, "unused site answers")
        steps = [(e["round"], e.get("candidate_id"), e["decision"]) for e in tr["attempts"]]
    require(len(steps) == 4, "incomplete path")
    states = [seed]
    best = None
    trace = []
    for step, cid, decision in steps:
        parent = (
            r["steps"][step - 1]["parent"]
            if a == "A"
            else tr["attempts"][step - 1]["parent_candidate_id"]
        )
        require(parent == best, "wrong training parent")
        item = {"step": step, "decision": decision, "parent": best}
        if cid in scores and cid is not None:
            candidate = scores[cid]
            require(len(candidate) == prefix, "incomplete scored candidate")
            item["candidate"] = counts(candidate)
            item["lost_parent_repairs"] = {
                k: relapse([subset(seed, k), subset(states[-1], k), subset(candidate, k)])
                for k in "DV"
            }
            for key, reference in [("vs_parent", states[-1]), ("vs_original", seed)]:
                item[key] = {
                    k: training_delta(
                        subset(reference, k), subset(candidate, k), subset(scores[r["retained"]], k)
                    )
                    for k in "DV"
                }
            improved = counts(candidate)["V"] > counts(states[-1])["V"]
            require(improved == decision.startswith("accept"), "not official hard gate")
            if improved:
                states.append(candidate)
                best = cid
        else:
            require(not decision.startswith("accept"), "unscored acceptance")
        item["retained"] = best
        item["scores"] = counts(states[-1])
        trace.append(item)
    require(best == r["retained"], "retention mismatch")
    return trace, {p: relapse([subset(s, p) for s in states]) for p in "DV"}


def assess(record):
    require(record["plan"] == study.plan(), "experiment specification drift")
    reports = {}
    for n, task in record["plan"]["tasks"].items():
        p = {**task, "cases": {k: c for k, c in task["cases"].items() if not k.startswith("T")}}
        frozen = record["frozen"][n]
        r = record["results"][n]
        test = r["test"]
        measured = defaultdict(dict)
        require(frozen["original"] == p["seed"] and len(test["receipts"]) <= 224, "wrong baseline")
        for row in test["receipts"]:
            i = row["case"]
            require(i.startswith("T") and i not in measured[row["system_sha"]], "test overlap")
            measured[row["system_sha"]][i] = site.score(
                site.GRADER, task["cases"][i], row["content"]
            )
        require(
            measured == test["rows"]
            and set(measured) == set(map(digest, frozen.values()))
            and all(len(v) == 32 for v in measured.values()),
            "bad test",
        )
        u = usage(test["receipts"], [])
        require(u["micro"] <= 1500000, "test budget")
        baseline = measured[digest(p["seed"])]
        out = reports[n] = {"test_usage": u, "arms": {}}
        finals = {}
        for a in study.ARMS:
            arm = r[a]
            for i, (x, y) in enumerate(
                zip(arm["receipts"][:28], r["B"]["receipts"][:28], strict=True)
            ):
                require(
                    x["request_sha256"] == y["request_sha256"]
                    and x["content"] == y["content"]
                    and x["shared"] == (a != "B"),
                    "non-identical baseline",
                )
            require(not any(x["shared"] for x in arm["receipts"][28:]), "unexpected rollouts")
            budget = usage(arm["receipts"], arm["retries"])
            require(
                budget["logical"] <= 1600
                and budget["cap_micro"] == arm["peak_uncached_micro_cny"] <= 5000000,
                "budget",
            )
            trace, recurrence = path(p, arm, a)
            ids = [s["retained"] for s in trace if s["decision"].startswith("accept")]
            if ids:
                require(frozen[a + "-first"] == arm["versions"][str(ids[0])], "wrong first")
            require(
                frozen[a + "-final"] == arm["versions"].get(str(arm["retained"]), p["seed"]),
                "wrong final",
            )
            final = finals[a] = measured[digest(frozen[a + "-final"])]
            report = out["arms"][a] = {
                "stop": arm.get("stop", "max_rounds_reached"),
                "usage": budget,
                "training": trace,
                "recurrence": recurrence,
                "final": compare(baseline, final),
            }
            if ids:
                first = measured[digest(frozen[a + "-first"])]
                report.update(
                    first=compare(baseline, first),
                    later=compare(first, final),
                    distinct=frozen[a + "-first"] != frozen[a + "-final"],
                )
                if report["distinct"]:
                    report["unseen_recurrence"] = relapse([baseline, first, final])
            if a == "C":
                report["probes"] = audit_probes(arm)
        out["C_vs_B"] = compare(finals["B"], finals["C"])
        out["C_vs_A"] = compare(finals["A"], finals["C"])
    usages = [g["test_usage"] for g in reports.values()] + [
        a["usage"] for g in reports.values() for a in g["arms"].values()
    ]
    total = {
        k: sum(u[k] for u in usages)
        for k in ("requests", "micro", "tokens", "cached", "retries", "target", "optimizer")
    }
    require(total["requests"] <= 10048 and total["micro"] <= 33000000, "overall budget exceeded")
    return {"total": total, "elapsed_seconds": record["elapsed_seconds"], "businesses": reports}


def export(record, out):
    result = assess(record)
    raw = json.dumps(record, ensure_ascii=False)
    require(not site.UNSAFE.search(raw), "sensitive data")
    out.mkdir(exist_ok=False, parents=True)
    write(out / "summary.json", result)
    write(out / "frozen.json", record["frozen"])
    with (out / "versions.diff").open("w", encoding="utf-8") as stream:
        for name, group in record["results"].items():
            seed = record["frozen"][name]["original"]
            for a in study.ARMS:
                drafts = group[a]["versions"]
                for item in result["businesses"][name]["arms"][a]["training"]:
                    parent = drafts.get(str(item["parent"]), seed)
                    step = str(item["step"])
                    if step not in drafts:
                        continue
                    label = name + "/" + a + "/"
                    lines = difflib.unified_diff(
                        parent.splitlines(),
                        drafts[step].splitlines(),
                        label + str(item["parent"] or "seed"),
                        label + step + " " + item["decision"],
                        lineterm="",
                    )
                    for line in lines:
                        print(line, file=stream)
    (out / "receipts.json.gz").write_bytes(gzip.compress(raw.encode(), mtime=0))
    with (out / "paired.tsv").open("w", encoding="utf-8-sig", newline="") as f:
        table = csv.writer(f, delimiter="\t")
        table.writerow(["业务", "题号", "版本", "正确", "错误字段", "题面", "参考", "输出"])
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
    return result


if __name__ == "__main__":
    if study.ARCHIVE.exists():
        record = json.loads(gzip.decompress((study.ARCHIVE / "receipts.json.gz").read_bytes()))
        result = assess(record)
        require(result == load(study.ARCHIVE / "summary.json"), "audit drift")
    else:
        result = export(collect(study.OUT), study.ARCHIVE)
    print(canonical(result["total"]))
