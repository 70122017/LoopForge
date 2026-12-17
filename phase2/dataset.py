"""Freeze a small, group-disjoint pilot from the existing synthetic fixtures."""

from collections import Counter
from difflib import SequenceMatcher
import hashlib
from itertools import combinations
import json
from pathlib import Path
import random
import re


MAIL_PATH = Path("evals/emails.jsonl")
GOLD_PATH = Path("evals/extraction_expected.jsonl")


def digest(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def _read_rows(path: Path, contents: bytes) -> dict[str, dict]:
    rows = {}
    for line in contents.decode("utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row["case_id"] in rows or row.get("source") != "synthetic":
            raise ValueError(f"Duplicate case ID or non-synthetic row in {path.name}")
        rows[row["case_id"]] = row
    return rows


def _group_cases(cases: list[dict]) -> None:
    parents = list(range(len(cases)))

    def root(index: int) -> int:
        while index != parents[index]:
            index = parents[index]
        return index

    def normalize(mail: dict) -> str:
        return re.sub(r"\s+", "", f"{mail['subject']}\n{mail['body']}".casefold())

    bodies = [normalize(case["mail"]) for case in cases]
    for left, right in combinations(range(len(cases)), 2):
        a, b = cases[left]["mail"], cases[right]["mail"]
        same_scenario = bool(a.get("scenario") and a.get("scenario") == b.get("scenario"))
        near_duplicate = SequenceMatcher(None, bodies[left], bodies[right]).ratio() >= 0.90
        if same_scenario or near_duplicate:
            parents[root(right)] = root(left)

    for index, case in enumerate(cases):
        case["family_id"] = cases[root(index)]["case_id"]


def _one_per_family(cases: list[dict], seed: int) -> list[dict]:
    ordered = sorted(cases, key=lambda case: case["case_id"])
    random.Random(seed).shuffle(ordered)
    representatives = {}
    for case in ordered:
        representatives.setdefault(case["family_id"], case)
    return list(representatives.values())


def _load_fixture(root: Path) -> tuple[list[dict], dict]:
    mail_bytes = (root / MAIL_PATH).read_bytes()
    gold_bytes = (root / GOLD_PATH).read_bytes()
    mails = _read_rows(MAIL_PATH, mail_bytes)
    labels = _read_rows(GOLD_PATH, gold_bytes)
    if set(mails) != set(labels):
        raise ValueError("Synthetic mail and label IDs differ")
    cases = []
    for case_id, mail in sorted(mails.items()):
        label = labels[case_id]
        if mail["split"] != label["split"]:
            raise ValueError("Mail and label split differ")
        expected = {key: value for key, value in label.items() if key != "candidate_output"}
        cases.append({"case_id": case_id, "mail": mail, "expected": expected})
    _group_cases(cases)
    return cases, {str(MAIL_PATH): digest(mail_bytes), str(GOLD_PATH): digest(gold_bytes)}


def prepare_pilot(root: Path, seed: int) -> tuple[dict[str, list[dict]], dict]:
    cases, hashes = _load_fixture(root)
    dev_cases = [case for case in cases if case["mail"]["split"] == "development"]
    holdout_cases = [case for case in cases if case["mail"]["split"] == "holdout"]
    dev_families = {case["family_id"] for case in dev_cases}
    eligible_final = [case for case in holdout_cases if case["family_id"] not in dev_families]
    dev = _one_per_family(dev_cases, seed)
    final = _one_per_family(eligible_final, seed)
    if len(dev) < 7 or len(final) < 4:
        raise ValueError("Insufficient disjoint families for the pilot")
    split = {"train": dev[:4], "validation": dev[4:6], "gate": dev[6:7], "holdout": final[:4]}
    manifest = {
        "fixture_counts": dict(Counter(case["mail"]["split"] for case in cases)),
        "source_hashes": hashes,
        "grouping": "same scenario or 0.90 normalized subject+body similarity; one case per family",
        "holdout_rows_excluded_for_dev_overlap": len(holdout_cases) - len(eligible_final),
        "case_ids": {name: [case["case_id"] for case in rows] for name, rows in split.items()},
    }
    return split, manifest


def prepare_followup(
    root: Path,
    seed: int,
    previous_manifest: dict,
    excluded_final_ids: set[str] | None = None,
) -> tuple[dict[str, list[dict]], dict]:
    """Keep the pilot's development split and separate old from fresh holdout."""
    cases, hashes = _load_fixture(root)
    previous_dataset = previous_manifest.get("dataset")
    if not isinstance(previous_dataset, dict) or previous_dataset.get("source_hashes") != hashes:
        raise ValueError("The previous manifest does not match the current fixture hashes")
    previous_ids = previous_dataset.get("case_ids")
    if not isinstance(previous_ids, dict):
        raise ValueError("The previous manifest must record its case IDs")

    indexed = {case["case_id"]: case for case in cases}
    split = {}
    used_ids = set()
    used_families = set()
    for name, count in (("train", 4), ("validation", 2), ("gate", 1), ("holdout", 4)):
        ids = previous_ids.get(name)
        if not isinstance(ids, list) or len(ids) != count:
            raise ValueError(f"The previous manifest must list {count} case IDs in {name}")
        selected = []
        source_split = "holdout" if name == "holdout" else "development"
        for case_id in ids:
            if not isinstance(case_id, str) or case_id not in indexed:
                raise ValueError(f"Unknown case ID in the previous {name} split")
            case = indexed[case_id]
            family_id = case["family_id"]
            if case["mail"]["split"] != source_split:
                raise ValueError(f"An item in the previous {name} split came from the wrong source split")
            if case_id in used_ids or family_id in used_families:
                raise ValueError("The previous manifest reuses a case ID or family")
            selected.append(case)
            used_ids.add(case_id)
            used_families.add(family_id)
        split["regression" if name == "holdout" else name] = selected

    dev_families = {case["family_id"] for case in cases if case["mail"]["split"] == "development"}
    if any(case["family_id"] in dev_families for case in split["regression"]):
        raise ValueError("The previous holdout contains a development family")

    previous_final_ids = {case["case_id"] for case in split["regression"]}
    observed_ids = previous_final_ids | (excluded_final_ids or set())
    if not observed_ids <= indexed.keys():
        raise ValueError("An excluded final case ID is not in the current fixtures")
    observed_families = {indexed[case_id]["family_id"] for case_id in observed_ids}
    exclusions = {"development_family": 0, "observed_case": 0, "observed_family": 0}
    fresh = []
    for case in cases:
        if case["mail"]["split"] != "holdout":
            continue
        if case["case_id"] in observed_ids:
            exclusions["observed_case"] += 1
        elif case["family_id"] in dev_families:
            exclusions["development_family"] += 1
        elif case["family_id"] in observed_families:
            exclusions["observed_family"] += 1
        else:
            fresh.append(case)
    if not fresh:
        raise ValueError("No unobserved, family-disjoint holdout cases remain")
    random.Random(seed).shuffle(fresh)
    split["holdout"] = fresh

    manifest = {
        "fixture_counts": dict(Counter(case["mail"]["split"] for case in cases)),
        "source_hashes": hashes,
        "grouping": "same scenario or 0.90 normalized subject+body similarity; disjoint between partitions",
        "holdout_rows_excluded_for_dev_overlap": sum(
            case["family_id"] in dev_families for case in cases if case["mail"]["split"] == "holdout"
        ),
        "holdout_exclusion_counts": exclusions,
        "observed_final_case_ids": sorted(observed_ids),
        "partition_counts": {name: len(rows) for name, rows in split.items()},
        "case_ids": {name: [case["case_id"] for case in rows] for name, rows in split.items()},
    }
    return split, manifest
