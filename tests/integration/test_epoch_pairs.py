"""Offline tests of contract diagnosis, gate evidence and prospective pairing."""

import gzip
import json
from collections import Counter
from copy import deepcopy

import pytest

from packages.benchmark import epoch_mechanisms, epoch_pairs, epoch_repeat
from packages.benchmark.epoch_study import digest, plan, slow_versions
from packages.benchmark.finqa_g02_search import StopSearch
from packages.optimizers.skillopt_review import UnsafeEdit, check_protected, protection_diagnostic


@pytest.fixture(scope="module")
def prior():
    pytest.importorskip("skillopt")
    return json.loads(gzip.decompress((epoch_repeat.EVIDENCE / "receipts.json.gz").read_bytes()))


def test_protection_veto_preserved():
    text = "## 输出格式\n仅输出 JSON 对象，恰含名称、日期两个键。\n禁止调用工具。"
    for replacement, kind in [
        (text + "\n自检后改用输出 XML。", "additional_declaration"),
        (text + "\n先检查，再输出 JSON。", "checklist_restatement"),
        (text + "\n仅输出 JSON 对象，键名恰为名称、日期，类型正确。", "checklist_restatement"),
        (text + "\n仅输出 JSON 对象，键名恰为名称、地址，类型正确。", "additional_declaration"),
        (text.replace("名称", "备注"), "protected_text_changed"),
        (text.replace("禁止", "允许"), "protected_text_changed"),
    ]:
        with pytest.raises(UnsafeEdit):
            check_protected(text, replacement, ["禁止调用工具。"])
        assert protection_diagnostic(text, replacement, ["禁止调用工具。"])["kind"] == kind


def test_gate_replay_uses_only_training_and_does_not_override(prior):
    record = deepcopy(prior)
    for n, group in record["results"].items():
        group.pop("test")
        group.pop("frozen")
        cases = record["plan"]["tasks"][n]["cases"]
        for key in list(cases):
            if key.startswith("T"):
                del cases[key]
    before = digest(record)
    report = epoch_mechanisms.inspect_training(record)
    assert digest(record) == before
    assert Counter(d["kind"] for d in report["blocks"].values()) == {
        "protected_text_changed": 1,
        "checklist_restatement": 2,
    }
    assert len(report["proposals"]) == 63
    case = report["proposals"]["print-41-C-4-slow"]
    assert all(case["gates"].values())
    assert case["validation_lost"] == {"24": ["复核"], "28": ["复核"]}
    assert case["stable_success_lost"] == {"13": ["复核"], "14": ["复核"]}
    assert case["before"] == [8, 56] and case["after"] == [9, 57]


def test_archived_parent_is_the_actual_working_text(prior):
    r = deepcopy(prior["results"]["course"]["search"]["17-C"])
    p = prior["plan"]["tasks"]["course"]
    versions = slow_versions(r, p["seed"])
    assert versions["slow-6-parent"] != r["versions"]["2"]
    assert versions["slow-6-child"] == r["versions"]["8"]
    row = next(x for x in r["receipts"] if x.get("phase") == "rollout_curr" and x["step"] == 6)
    row["system_sha"] = digest(r["versions"]["2"])
    with pytest.raises(StopSearch, match="parent drift"):
        slow_versions(r, p["seed"])


def test_fresh_holdout_and_cap(prior):
    new = epoch_pairs.protocol()
    for n, p in new["tasks"].items():
        old = [plan()["tasks"][n], prior["plan"]["tasks"][n]]
        prior_questions = {c["question"] for prev in old for c in prev["cases"].values()}
        for k, c in p["cases"].items():
            if k.startswith("T"):
                assert c["question"] not in prior_questions
            else:
                assert all(c == prev["cases"][k] for prev in old)
        assert len(p["prior_pairs"]) == 2
    assert (
        12 * new["max_micro_per_training"] + 2 * new["max_micro_per_test_task"]
        == 28_000_000
        == new["max_micro"]
    )
    assert (
        4 * (sum(new["target_max"].values()) + 3 * 74) + 40 * (1 + 18 + 8 + 2)
        == 5392
        <= new["max_requests"]
        == 5400
    )


def test_frozen_adoptions_and_replay():
    pytest.importorskip("skillopt")
    path = epoch_pairs.EVIDENCE
    record = json.loads(gzip.decompress((path / "receipts.json.gz").read_bytes()))
    report = epoch_pairs.audit(record)
    assert digest(report) == digest(json.loads((path / "summary.json").read_text()))
    evidence = json.loads((path / "mechanisms.json").read_text())
    assert epoch_mechanisms.inspect_training(record) == evidence[path.name]
    slow = evidence[path.name]["proposals"]["print-41-C-4-slow"]
    assert slow["stable_success_lost"] == {"3": ["复核"]}
    assert slow["validation_lost"] == {}
    pairs = report["tasks"]["print"]["adoptions"]
    assert set(pairs) == {"prior-41-C-slow-4", "41-C-slow-4"}
    assert pairs["41-C-slow-4"]["lost"] == {"T09": ["复核"], "T18": ["复核"]}
    group = record["results"]["print"]
    group["frozen"]["texts"]["41-C-slow-4-child"] = group["frozen"]["texts"]["41-C-final"]
    with pytest.raises(StopSearch, match="frozen version mismatch"):
        epoch_pairs.audit(record)
