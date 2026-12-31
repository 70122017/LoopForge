"""Extract six English writing pairs from locally cached NVIDIA HelpSteer2.

Wang et al. (2024), CC BY 4.0. Text and two human scores are copied verbatim.
https://huggingface.co/datasets/nvidia/HelpSteer2/tree/990b2711a36180dd19d9c94b8627844866f8982a
"""

import argparse
import gzip
import json
from pathlib import Path

from packages.benchmark.materials import digest, unique_object
from packages.evaluation.comparison import fingerprint

TRAIN_SHA = "c0d7e91d738d42e8a08070db26c4c09a9c7631308e1f0fd380ff43d130c9f713"
INDIVIDUAL_SHA = "53435e0e2926620bf08ce91f278d7368ee6903f416a47764fe8839f3b71b3ab4"
# One-based train line numbers, fixed by prompt before inspecting ratings.
PAIRS = {
    "haiku": 1337,
    "apology": 2587,
    "consultancy": 7777,
    "emoji": 9853,
    "birthday": 12311,
    "paris": 15787,
}


def _records(path: Path, expected: str):
    with path.open("rb") as stream:
        if digest(stream.read()) != expected:
            raise ValueError(f"HelpSteer2 archive checksum mismatch: {path.name}")
        stream.seek(0)
        with gzip.GzipFile(fileobj=stream) as data:
            for number, line in enumerate(data, 1):
                yield number, json.loads(line, object_pairs_hook=unique_object)


def _rating(uid, candidate, number, record, *, individual=False):
    scores = {name: record[name] for name in ("helpfulness", "coherence")}
    for score in scores.values():
        values = score if individual else [score]
        if (
            not isinstance(values, list)
            or not values
            or any(type(v) is not int or not 0 <= v <= 4 for v in values)
        ):
            raise ValueError("Invalid HelpSteer2 rating")
    return {
        "id": uid,
        "candidate": candidate,
        "row": number,
        **scores,
        "input_output_sha": fingerprint([record["prompt"], record["response"]]),
    }


def prepare(train: Path, individual: Path, output: Path):
    """Rebuild paired inputs and two separate annotation files without any model call."""
    wanted = {number + offset for number in PAIRS.values() for offset in (0, 1)}
    raw = {n: row for n, row in _records(train, TRAIN_SHA) if n in wanted}
    if raw.keys() != wanted:
        raise ValueError("Missing writing pairs")
    texts, aggregate, selected = [], [], {}
    for uid, first in PAIRS.items():
        prompt = raw[first]["prompt"]
        answers = {}
        for offset, candidate in enumerate(("a", "b")):
            n = first + offset
            row = raw[n]
            key = (prompt, row["response"])
            if key in selected or row["prompt"] != prompt:
                raise ValueError("Ambiguous or unpaired writing records")
            answers[candidate] = row["response"]
            selected[key] = (uid, candidate)
            aggregate.append(_rating(uid, candidate, n, row))
        texts.append({"id": uid, "input": prompt, "responses": answers})

    # The disagreements file has a different order and includes non-train items.
    # Keep only exact matches for the twelve selected train records.
    annotations = {}
    for n, row in _records(individual, INDIVIDUAL_SHA):
        key = (row["prompt"], row["response"])
        if key not in selected:
            continue
        if key in annotations:
            raise ValueError("Ambiguous individual ratings")
        annotations[key] = _rating(*selected[key], n, row, individual=True)
    if annotations.keys() != selected.keys():
        raise ValueError("Missing individual ratings")

    output.mkdir(parents=True, exist_ok=False)
    for name, records in (
        ("helpsteer2", texts),
        ("human", aggregate),
        ("individual", [annotations[key] for key in selected]),
    ):
        with (output / f"{name}.jsonl").open("x", encoding="utf-8") as dest:
            for record in records:
                dest.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("train", type=Path, help="Pinned HelpSteer2 train.jsonl.gz")
    cli.add_argument("--individual", type=Path, required=True, help="Pinned disagreements.jsonl.gz")
    cli.add_argument("--output", type=Path, required=True, help="A new directory")
    args = cli.parse_args()
    prepare(args.train, args.individual, args.output)
