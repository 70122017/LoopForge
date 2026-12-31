"""Post-P0 experiment isolation and accounting. No network or credentials."""

from collections import Counter

from packages.benchmark.epoch_repeat import EVIDENCE, ORIGINAL, RUNS, protocol
from packages.benchmark.epoch_study import ARCHIVE, OUT, SPLITS, digest, plan


def test_replication_reuses_only_the_training_protocol():
    previous, new = plan(), protocol()
    assert digest(previous) == ORIGINAL == new["original_plan"]
    assert RUNS != OUT and EVIDENCE != ARCHIVE
    for name, task in previous["tasks"].items():
        rows = new["tasks"][name]["cases"]
        assert Counter(r["partition"] for r in rows.values()) == SPLITS
        assert Counter(r["family_id"] for r in rows.values()).most_common()[0][1] == 4
        assert len({r["family_id"] for r in rows.values()}) == 13
        old = task["cases"]
        for idx, row in rows.items():
            if idx.startswith("T"):
                assert row["family_id"] not in {r["family_id"] for r in old.values()}
                assert row["question"] not in {r["question"] for r in old.values()}
                assert row["expected_answer"] not in row["question"]
            else:
                assert row == old[idx]
        assert task["seed"] == new["tasks"][name]["seed"]
        assert task["settings"] == new["tasks"][name]["settings"]


def test_frozen_comparison_budget():
    p = protocol()
    assert p["arms"] == {"A": (1, 0), "B": (3, 0), "C": (3, 20)}
    assert p["steps"] == 6 and p["slow_gate"] and not p["meta"]
    assert p["seeds"] == (17, 41)
    assert (
        12 * p["max_micro_per_training"] + 2 * p["max_micro_per_test_task"]
        == p["max_micro"]
        == 27_000_000
    )
    # Two repetitions per task. Up to two transport retries per training.
    n = 4 * (sum(p["target_max"].values()) + 3 * (p["optimizer_max"] + 2))
    assert n + 40 * (1 + 3 * 3 * 2) == 4992 <= p["max_requests"] == 5000


def test_receipts_and_interruption_are_reproducible():
    import gzip
    import json

    import pytest

    from packages.benchmark.epoch_repeat import audit
    from packages.benchmark.finqa_g02_search import StopSearch

    record = json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes()))
    checked = audit(record)
    assert digest(checked) == digest(json.loads((EVIDENCE / "summary.json").read_text()))
    assert checked["totals"]["requests"] == 3661
    assert checked["totals"]["unconfirmed"] == 1
    runs = checked["tasks"]["print"]["runs"]
    assert runs["17-A"]["stages"]["incomplete"]["requests"] == 17
    assert runs["17-A"]["final_candidate"] == 3 and not runs["17-A"]["passed"]
    assert runs["41-C"]["slow_pairs"][0]["test_change"]["regressed"] == ["T13", "T14"]
    assert checked["tasks"]["course"]["runs"]["17-C"]["slow_pairs"][-1]["test_change"] is None
    record["results"]["print"]["search"]["17-A"]["unconfirmed"][0]["request_sha256"] = "wrong"
    with pytest.raises(StopSearch, match="partial request drift"):
        audit(record)
