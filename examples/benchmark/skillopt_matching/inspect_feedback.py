"""Summarize a completed ablation without contacting the model or changing selection."""

import json
from collections import Counter

from packages.benchmark.matching_feedback import ARCHIVE, cost, load, partitions
from packages.benchmark.three_way_match import oracle, pieces


def breakdown(raw, rows):
    """Count business fields. Check the gap using the model's own units, even when wrong."""
    good = set()
    correct = []
    stats = Counter()
    for row, result in zip(raw, rows, strict=True):
        ref = oracle(row)
        try:
            answer = json.loads(result["content"])
        except ValueError:
            answer = {}
        ident = result["case"]
        if answer == ref:
            correct.append(ident)
        order = {k: (rate, pack) for k, _, rate, pack in row[2]}
        for n, (k, qty, price) in enumerate(row[4], 1):
            line = f"F{n}"
            actual = answer.get(line, {}) if isinstance(answer, dict) else {}
            if not isinstance(actual, dict):
                actual = {}
            for field, expected in ref[line].items():
                got = actual.get(field)
                stats["fields"] += 1
                if type(got) is type(expected) and got == expected:
                    good.add((ident, line, field))
                    stats[field] += 1
            units = actual.get("units")
            if k in order and type(units) is int and type(actual.get("gap")) is int:
                ceiling, pack = order[k]
                gap = pieces(qty, pack) * price - units * min(price, ceiling)
                stats["checkable"] += 1
                stats["inconsistent_gap"] += int(gap != actual["gap"])
    return correct, good, dict(stats)


def summarize(record):
    names = {"original": record["controls"][:32], "first": record["controls"][32:]}
    for name, arm in record["arms"].items():
        receipt = arm["receipts"]
        step = arm["result"]["trace"]["attempts"][0]
        items = [r for r in receipt if r["role"] == "target"]
        if items:
            names[name] = items
        print(
            name,
            step["decision"],
            len(step.get("edits", [])),
            "edits",
            len(receipt),
            "calls",
            cost(receipt) / 1e6,
            "CNY",
            arm["observed"],
        )
    for split, raw in partitions().items():
        print(split)
        ids = {c["id"] for c in record["plan"]["cases"] if c["partition"] == split}
        fields = {}
        for name, items in names.items():
            rows = sorted((r for r in items if r["case"] in ids), key=lambda r: r["case"])
            correct, good, stats = breakdown(raw, rows)
            fields[name] = good
            print(name, correct, len(good), stats)
            for ref in ["original", "first", "A"]:
                if name != ref and ref in fields:
                    print(
                        " vs",
                        ref,
                        "fixed",
                        len(good - fields[ref]),
                        "lost",
                        len(fields[ref] - good),
                    )
            if split == "train":
                print(
                    " D13 F1, D15 F3",
                    *[json.loads(rows[i]["content"])[line] for i, line in [(12, "F1"), (14, "F3")]],
                )


if __name__ == "__main__":
    summarize(load(ARCHIVE))
