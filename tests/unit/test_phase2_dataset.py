"""Regression checks for sample-family isolation and label sanitization."""

from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path

import pytest

from phase2.dataset import GOLD_PATH, MAIL_PATH, digest, prepare_followup, prepare_pilot


def test_pilot_uses_separate_synthetic_families_and_annotation_fields():
    root = Path(__file__).resolve().parents[3] / "z-mail-agent"
    if not (root / "evals/emails.jsonl").is_file():
        pytest.skip("The read-only sibling z-mail-agent checkout is not present")

    partitions, manifest = prepare_pilot(root, seed=0)
    assert {key: len(cases) for key, cases in partitions.items()} == {
        "train": 4, "validation": 2, "gate": 1, "holdout": 4,
    }
    for left, right in combinations(partitions.values(), 2):
        assert {case["family_id"] for case in left}.isdisjoint(case["family_id"] for case in right)
    for name, cases in partitions.items():
        source_split = "holdout" if name == "holdout" else "development"
        for case in cases:
            assert case["mail"]["source"] == "synthetic"
            assert case["mail"]["split"] == source_split
            assert "candidate_output" not in case["expected"]
    assert prepare_pilot(root, seed=0)[1] == manifest


@pytest.fixture
def followup_fixture(tmp_path):
    mails = []

    def add(case_id, split, *, scenario=None, same_text_as=None):
        source = next((mail for mail in mails if mail["case_id"] == same_text_as), None)
        mails.append({
            "case_id": case_id,
            "source": "synthetic",
            "split": split,
            "scenario": scenario or case_id,
            "subject": source["subject"] if source else case_id,
            "body": source["body"] if source else chr(65 + len(mails)) * 60,
        })

    sections = {"train": ["d2", "d1", "d3", "d4"], "validation": ["d6", "d5"], "gate": ["d7"]}
    for ids in sections.values():
        for case_id in ids:
            add(case_id, "development")
    sections["holdout"] = ["old2", "old1", "old3", "old4"]
    for case_id in sections["holdout"]:
        add(case_id, "holdout")
    add("old2-sibling", "holdout", scenario="old2")
    add("seen-holdout", "holdout")
    add("seen-holdout-sibling", "holdout", scenario="seen-holdout")
    add("seen-challenge", "challenge")
    add("seen-challenge-sibling", "holdout", scenario="seen-challenge")
    add("dev-exact-duplicate", "holdout", same_text_as="d2")
    add("fresh1", "holdout", scenario="new")
    add("fresh2", "holdout", scenario="new")
    add("fresh3", "holdout")
    labels = [
        {"case_id": case["case_id"], "source": "synthetic", "split": case["split"],
         "candidate_output": "excluded", "company": "Acme"} for case in mails
    ]
    (tmp_path / "evals").mkdir()
    hashes = {}
    for path, rows in ((MAIL_PATH, mails), (GOLD_PATH, labels)):
        contents = "\n".join(json.dumps(row) for row in rows)
        (tmp_path / path).write_text(contents, encoding="utf-8")
        hashes[str(path)] = digest(contents)
    previous = {"dataset": {"source_hashes": hashes, "case_ids": sections}}
    return tmp_path, previous


def test_followup_freezes_prior_partitions_and_excludes_observed_families(followup_fixture):
    root, previous = followup_fixture
    excluded = {"seen-holdout", "seen-challenge"}
    partitions, manifest = prepare_followup(root, seed=0, previous_manifest=previous,
                                            excluded_final_ids=excluded)
    ids = manifest["case_ids"]
    for name in ("train", "validation", "gate"):
        assert ids[name] == previous["dataset"]["case_ids"][name]
    assert ids["regression"] == previous["dataset"]["case_ids"]["holdout"]
    assert set(ids["holdout"]) == {"fresh1", "fresh2", "fresh3"}
    assert manifest["partition_counts"] == {name: len(rows) for name, rows in partitions.items()}
    assert manifest["holdout_exclusion_counts"] == {
        "development_family": 1, "observed_case": 5, "observed_family": 3,
    }
    for left, right in combinations(partitions.values(), 2):
        assert {case["family_id"] for case in left}.isdisjoint(case["family_id"] for case in right)
    assert "candidate_output" not in partitions["holdout"][0]["expected"]
    assert prepare_followup(root, 0, previous, excluded)[1] == manifest


def test_followup_rejects_stale_manifests_overlap_and_exhaustion(followup_fixture):
    root, previous = followup_fixture
    stale = deepcopy(previous)
    stale["dataset"]["source_hashes"][str(MAIL_PATH)] = "wrong"
    with pytest.raises(ValueError, match="fixture hashes"):
        prepare_followup(root, 0, stale)

    duplicate = deepcopy(previous)
    duplicate["dataset"]["case_ids"]["validation"][0] = "d1"
    with pytest.raises(ValueError, match="reuses a case ID or family"):
        prepare_followup(root, 0, duplicate)

    overlap = deepcopy(previous)
    overlap["dataset"]["case_ids"]["holdout"][0] = "dev-exact-duplicate"
    with pytest.raises(ValueError, match="case ID or family|development family"):
        prepare_followup(root, 0, overlap)

    with pytest.raises(ValueError, match="No unobserved"):
        prepare_followup(root, 0, previous, {"seen-holdout", "seen-challenge", "fresh1", "fresh3"})
