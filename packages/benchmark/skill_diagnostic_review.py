"""Rebuild the reference Skill diagnostic from archived answers without network access."""

import csv
import gzip
import json
from collections import Counter, defaultdict

from packages.benchmark.skill_diagnostic import ARCHIVE, CAP, LIMIT, digest, plan, require, site


def grade(case, content):
    ref = json.loads(case["expected_answer"])
    graded = site.score(site.GRADER, case, content)
    try:
        obj = json.loads(content)
    except ValueError:
        obj = None
    schema = (
        isinstance(obj, dict)
        and obj.keys() == ref.keys()
        and all(type(obj[k]) is type(v) for k, v in ref.items())
    )
    return {
        "ok": graded["ok"],
        "fields": {k for k in ref if "/" + k in graded["checks"]},
        "schema": schema,
        "action": obj.get("处理") if isinstance(obj, dict) else None,
        "content": content,
    }


def tab(path, rows):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def group(p, result):
    require(result["plan_sha"] == digest(p), "plan mismatch")
    rows = result["rows"]
    require(
        len(rows) <= LIMIT and sum(r["cost"] for r in rows) == result["micro_cny"] <= CAP, "budget"
    )
    grouped = defaultdict(dict)
    for job, r in zip(p["order"][: len(rows)], rows, strict=True):
        rep, n, k, arm, h = job
        require(r["request_sha256"] == h, "wrong order")
        if "error" in r:
            continue
        require(
            r["model"] == site.MODEL
            and r["role"] == "target"
            and 2 * r["input"] + 8 * r["output"] == r["cost"],
            "receipt",
        )
        grouped[n, k, arm][rep] = grade(p["dev"][n][k], r["content"])
    return grouped


def compare(p, grouped):
    detail = []
    summaries = []
    for name, dev in p["dev"].items():
        groups = defaultdict(list)
        for k, c in sorted(dev.items()):
            ref = json.loads(c["expected_answer"])
            responses = {arm: grouped[name, k, arm] for arm in "ABC"}
            if not all(len(x) == 3 for x in responses.values()):
                continue
            for arm, scores in responses.items():
                hits = sum(s["ok"] for s in scores.values())
                counts = Counter(f for s in scores.values() for f in s["fields"])
                passed = {f for f, v in counts.items() if v >= 2}
                if arm == "A":
                    a_ok, a_fields = hits >= 2, passed
                item = {
                    "business": name,
                    "case": k,
                    "expected": ref["处理"],
                    "arm": arm,
                    "trials": "".join(str(scores[i]["ok"]) for i in (1, 2, 3)),
                    "hits": hits,
                    "majority": int(hits >= 2),
                    "repair": int(not a_ok and hits >= 2),
                    "harm": int(a_ok and hits < 2),
                    "lost": ",".join(sorted(a_fields - passed)),
                    "gained": ",".join(sorted(passed - a_fields)),
                    "right": ",".join(sorted(passed)),
                    "format_errors": sum(not s["schema"] for s in scores.values()),
                    "actions": ",".join(str(s["action"]) for s in scores.values()),
                    "reference": c["expected_answer"],
                    **{f"answer_{i}": s["content"] for i, s in scores.items()},
                }
                detail.append(item)
                for label in ("all", ref["处理"]):
                    groups[label, arm].append(item)
        for (label, arm), items in sorted(groups.items()):

            def total(key, items=items):
                return sum(x[key] for x in items)

            def count_fields(key, items=items):
                return sum(len(x[key].split(",")) for x in items if x[key])

            summaries.append(
                {
                    "business": name,
                    "slice": label,
                    "arm": arm,
                    "cases": len(items),
                    "runs": "/".join(
                        str(sum(int(x["trials"][i]) for x in items)) for i in range(3)
                    ),
                    "stable": sum(x["hits"] == 3 for x in items),
                    "variable": sum(x["hits"] in (1, 2) for x in items),
                    "never": sum(x["hits"] == 0 for x in items),
                    "majority": total("majority"),
                    "repair": total("repair"),
                    "harm": total("harm"),
                    "lost": count_fields("lost"),
                    "gained": count_fields("gained"),
                    "right": count_fields("right"),
                    "format_errors": total("format_errors"),
                }
            )
    return detail, summaries


def fields(p, grouped, detail):
    """Keep the per-answer and per-case denominators separate."""
    table = defaultdict(Counter)
    for item in detail:
        n, k, a = item["business"], item["case"], item["arm"]
        for field in json.loads(p["dev"][n][k]["expected_answer"]):
            hits = sum(field in v["fields"] for v in grouped[n, k, a].values())
            for label in ("all", item["expected"]):
                table[n, label, a, field].update(
                    cases=1,
                    answers=3,
                    correct_answers=hits,
                    majority=int(hits >= 2),
                    stable=int(hits == 3),
                    lost=int(field in item["lost"].split(",")),
                    gained=int(field in item["gained"].split(",")),
                )
    return [
        dict(business=n, slice=label, arm=a, field=f, **v)
        for (n, label, a, f), v in sorted(table.items())
    ]


def review(folder=ARCHIVE):
    p = plan()
    with gzip.open(ARCHIVE / "receipts.json.gz", "rt", encoding="utf-8") as f:
        result = json.load(f)
    grouped = group(p, result)
    detail, summary = compare(p, grouped)
    rows = result["rows"]
    meta = {
        "plan_sha": digest(p),
        "receipt_digest": digest(result),
        "attempts": len(rows),
        "missing": [job[:4] for job in p["order"] if job[0] not in grouped[job[1:4]]],
        "elapsed_s": result["elapsed_s"],
        "micro_cny": result["micro_cny"],
        **{k: sum(r.get(k, 0) for r in rows) for k in ("input", "cached", "output")},
    }
    (folder / "summary.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    if detail:
        tab(folder / "cases.tsv", detail)
        tab(folder / "slices.tsv", summary)
        tab(folder / "fields.tsv", fields(p, grouped, detail))
    return meta


if __name__ == "__main__":
    print(review())
