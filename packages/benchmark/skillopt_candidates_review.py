"""Offline paired diagnostics for the existing candidate pool. No candidate is selected."""

import gzip
import json
from copy import deepcopy
from statistics import correlation, mean

from packages.benchmark import skillopt_candidates as study
from packages.benchmark.materials import digest
from packages.benchmark.skill_diagnostic_review import group
from packages.benchmark.skillopt_matched_review import table
from packages.benchmark.skillopt_refund import require


def ranks(seq):
    ordered = sorted(seq)
    return [ordered.index(x) + (ordered.count(x) + 1) / 2 for x in seq]


def spearman(x, y):
    if min(len(set(x)), len(set(y))) < 2:
        return None
    return round(correlation(ranks(x), ranks(y)), 4)


def delta(before, after):
    require(before.keys() == after.keys(), "unpaired questions")
    fixed = [k for k in before if not before[k]["ok"] and after[k]["ok"]]
    harmed = [k for k in before if before[k]["ok"] and not after[k]["ok"]]
    lost = {k: sorted(before[k]["fields"] - after[k]["fields"]) for k in before}
    return {
        "before_correct": sum(s["ok"] for s in before.values()),
        "before_wrong": sum(not s["ok"] for s in before.values()),
        "before_fields": sum(len(s["fields"]) for s in before.values()),
        "fixed": fixed,
        "harmed": harmed,
        "lost": {k: v for k, v in lost.items() if v},
        "fields": sum(map(len, lost.values())),
        "net": len(fixed) - len(harmed),
        "clean": bool(fixed) and not harmed and not any(lost.values()),
    }


def summarize(runs, cases):
    result = {}
    for label, pair in runs.items():
        hits = [sum(s["ok"] for s in r.values()) for r in pair]
        panels = {
            panel: mean(
                [sum(r[k]["ok"] for k, c in cases.items() if c["panel"] == panel) for r in pair]
            )
            for panel in ("A", "B")
        }
        result[label] = {
            "hits": hits,
            "average": mean(hits),
            "panels": panels,
            "stable": sum(pair[0][k]["ok"] and pair[1][k]["ok"] for k in cases),
            "flips": sum(pair[0][k]["ok"] != pair[1][k]["ok"] for k in cases),
            "correct_fields": [sum(len(s["fields"]) for s in r.values()) for r in pair],
        }
    return result


def top(scores, keys, panel=None):
    def measure(k):
        return scores[k]["panels"][panel] if panel else scores[k]["average"]

    best = max(map(measure, keys))
    return [k for k in keys if measure(k) == best]


def analyze(scores, metadata, arm):
    # Duplicate rounds share one candidate and one validation score.
    pool = {v["key"]: v["validation"] for v in metadata.values() if v["arm"] == arm}
    retained = metadata[arm + "-4"]["retained"]
    best = top(scores, pool)
    cross = {}
    for left, right in [("A", "B"), ("B", "A")]:
        winners = top(scores, pool, left)
        other = mean([scores[k]["panels"][right] for k in winners])
        cross[left] = {
            "winners": winners,
            "other_score": other,
            "gap": other - scores[retained]["panels"][right],
        }

    def ahead(x, y):
        return all(
            a > b for a, b in zip(scores[x]["hits"], scores[y]["hits"], strict=True)
        ) and all(scores[x]["panels"][j] > scores[y]["panels"][j] for j in ("A", "B"))

    return {
        "count": len(pool),
        "retained": retained,
        "top": best,
        "top_gap": scores[best[0]]["average"] - scores[retained]["average"],
        "top_vs_seed": scores[best[0]]["average"] - scores["seed"]["average"],
        "beats_retained": [k for k in pool if ahead(k, retained)],
        "beats_both": [k for k in pool if ahead(k, retained) and ahead(k, "seed")],
        "spearman": spearman(list(pool.values()), [scores[k]["average"] for k in pool]),
        "cross": cross,
    }


def unresolved(task, runs, keys):
    """Questions and fields missed on every available answer, excluding the seed."""
    missed = {}
    for k, case in task.items():
        attempts = [a[k] for label in keys for a in runs[label]]
        if any(a["ok"] for a in attempts):
            continue
        ref = json.loads(case["expected_answer"])
        missed[k] = {
            "action": ref["处理"],
            "never_correct": sorted(set(ref).difference(*(a["fields"] for a in attempts))),
        }
    return missed


def review(folder=study.ARCHIVE):
    p = study.plan()
    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt") as stream:
        result = json.load(stream)
    rows = result["rows"]
    require(len(rows) <= study.LIMIT and result["micro_cny"] <= study.CAP, "budget")
    answers = group(p, result)
    missing = [job[:4] for job in p["order"] if job[0] not in answers[job[1:4]]]
    totals = dict(
        attempts=len(rows),
        missing=missing,
        plan_sha=digest(p),
        receipts_sha=digest(result),
        micro_cny=result["micro_cny"],
        elapsed_s=result["elapsed_s"],
        **{key: sum(r.get(key, 0) for r in rows) for key in ("input", "output", "cached")},
    )
    require(not missing, f"missing {len(missing)} observations, no ranking")
    report = {"usage": totals, "businesses": {}}
    cases = [
        [
            "业务",
            "题组",
            "题号",
            "去重正文",
            "应处理",
            "题面",
            "参考答案",
            "第一答",
            "第二答",
            "第一遍正确",
            "第二遍正确",
            "第一遍正确字段",
            "第二遍正确字段",
        ]
    ]
    drafts = [
        [
            "业务",
            "轮次",
            "实际测量正文",
            "指纹",
            "实际父稿",
            "当时决定",
            "验证正确/12",
            "第一遍/32",
            "第二遍/32",
            "均分/32",
            "两遍全对",
            "正误波动",
            "A组均分/16",
            "B组均分/16",
            "相对原稿修复(两遍)",
            "误伤(两遍)",
            "丢字段(两遍)",
            "两遍均无损增益",
        ]
    ]
    for n, bodies in p["skills"].items():
        task = p["dev"][n]
        runs = {}
        for key in bodies:
            pair = [{k: answers[n, k, key][rep] for k in task} for rep in (1, 2)]
            runs[key] = pair
            for k, c in task.items():
                x, y = pair[0][k], pair[1][k]
                cases.append(
                    [
                        n,
                        c["panel"],
                        k,
                        key,
                        json.loads(c["expected_answer"])["处理"],
                        c["question"],
                        c["expected_answer"],
                        x["content"],
                        y["content"],
                        x["ok"],
                        y["ok"],
                        ",".join(sorted(x["fields"])),
                        ",".join(sorted(y["fields"])),
                    ]
                )
        scores = summarize(runs, task)
        metadata = deepcopy(p["versions"][n])
        arms = {arm: analyze(scores, metadata, arm) for arm in study.ARMS}
        for arm, stats in arms.items():
            keys = {v["key"] for v in metadata.values() if v["arm"] == arm}
            stats["unresolved"] = unresolved(task, runs, keys)
        for label, v in {
            "seed": {
                "key": "seed",
                "parent": "seed",
                "action": "original",
                "validation": metadata["direct-1"]["before"],
            },
            **metadata,
        }.items():
            key = v["key"]
            s = scores[key]
            v["comparisons"] = {
                other: [delta(b, a) for b, a in zip(runs[other], runs[key], strict=True)]
                for other in dict.fromkeys(["seed", v["parent"], v.get("retained", "seed")])
            }
            base = v["comparisons"]["seed"]
            drafts.append(
                [
                    n,
                    label,
                    key,
                    digest(bodies[key]),
                    v["parent"],
                    v["action"],
                    v["validation"],
                    *s["hits"],
                    s["average"],
                    s["stable"],
                    s["flips"],
                    *s["panels"].values(),
                    ",".join(str(len(d["fixed"])) for d in base),
                    ",".join(str(len(d["harmed"])) for d in base),
                    ",".join(str(d["fields"]) for d in base),
                    all(d["clean"] for d in base),
                ]
            )
        report["businesses"][n] = {
            "scores": scores,
            "arms": arms,
            "versions": metadata,
            "unresolved": unresolved(task, runs, set(bodies) - {"seed"}),
        }
    table(folder / "answers.tsv", cases)
    table(folder / "candidates.tsv", drafts)
    (folder / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return report


if __name__ == "__main__":
    summary = review()
    print(summary["usage"])
    for n, g in summary["businesses"].items():
        for arm, a in g["arms"].items():
            print(
                n, arm, a["retained"], a["top"], a["top_gap"], a["spearman"], len(a["unresolved"])
            )
