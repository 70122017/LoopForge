"""No provider calls. Matched evidence and independent full-answer validation."""

import gzip
import json
from collections import Counter
from copy import deepcopy

import pytest

from packages.benchmark import skillopt_matched as study
from packages.benchmark.skillopt_refund import StopSearch
from tests.integration.test_skillopt_v1_study import check_holdout

pytest.importorskip("skillopt")


def test_plan_and_unseen():
    plan = study.Experiment().plan()
    assert plan["max_calls"] == 4 * plan["training_cap"][0] + 2 * plan["test_cap"][0] == 2848
    assert plan["max_micro"] == 4 * plan["training_cap"][1] + 2 * plan["test_cap"][1] == 14000000
    assert plan["arms"]["official"] == study.value.ThreeWay().plan()["arms"]["official"]
    assert plan["train"] == {"official": 64, "direct": 64}
    for task in plan["tasks"].values():
        data = study.base.training(task, "B")
        batches = study.batches(data)
        assert [len(b) for b in batches] == [16] * 4
        assert Counter(k for b in batches for k in b) == Counter(f"D{i:02}" for i in range(1, 65))
        assert not any(k.startswith("T") for k in data["cases"])
    check_holdout(plan, 9)


def test_feedback_separation():
    t = study.base.training(study.Experiment().plan()["tasks"]["rental"], "B")
    expected = study.batches(t)
    program = study.value.program(t, matched=True)
    req = next(program)
    edits = 0
    while req[0] != "done":
        role, step, _, payload = req
        if role == "optimizer":
            edits += 1
            shown = json.loads(payload.rsplit("## 本轮开发结果\n", 1)[1])
            assert [r["id"] for r in shown] == expected[step - 1]
            assert all("last_rejected_actual" not in r for r in shown)
            assert all(
                c["question"] not in payload
                for k, c in t["cases"].items()
                if k not in expected[step - 1]
            )
            reply = json.dumps({"prompt": t["seed"] + str(step)})
        else:
            reply = [{"case": k, "content": "{}"} for k in payload]
        req = program.send(reply)
    assert edits == 4 and req[1]["retained"] is None


@pytest.mark.skipif(
    not (study.ARCHIVE / "receipts.json.gz").exists(), reason="requires archived matched experiment"
)
def test_real_receipts_and_tampering():
    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt") as f:
        raw = json.load(f)
    exp = study.Experiment()
    assert exp.assess(raw) == study.audit.verify_table(study.ARCHIVE)
    for name, group in raw["results"].items():
        task = study.base.training(raw["plan"]["tasks"][name], "B")
        for arm in study.ARMS:
            run = deepcopy(group[arm])
            row = next(
                x
                for x in run["receipts"]
                if x["role"] == "optimizer"
                and any(
                    c["question"] in x["editor_input"]["messages"][1]["content"]
                    for c in task["cases"].values()
                )
            )
            row["editor_input"]["messages"][1]["content"] += " changed"
            with pytest.raises(StopSearch, match="payload drift"):
                study.exposure(task, arm, run)
            row["editor_input"]["messages"][1]["content"] = row["editor_input"]["messages"][1][
                "content"
            ].removesuffix(" changed")
            assert study.digest(row["editor_input"]) == row["request_sha256"]
            row["step"] = 2
            with pytest.raises(StopSearch, match="evidence mismatch"):
                study.exposure(task, arm, run)


@pytest.mark.skipif(
    not (study.ARCHIVE / "receipts.json.gz").exists(), reason="requires archived matched experiment"
)
def test_rebuild_gates_and_slices(tmp_path):
    from packages.benchmark.skillopt_matched_review import review

    assert review(tmp_path) == 16
    for file in ("branches.tsv", "gates.tsv", "drafts.tsv", "boundary.tsv", "transfer.tsv"):
        assert (tmp_path / file).read_bytes() == (study.ARCHIVE / file).read_bytes()


@pytest.mark.skipif(
    not (study.ARCHIVE / "receipts.json.gz").exists(), reason="requires archived matched experiment"
)
def test_audit_rejects_swapped_fields_and_unexpected_inputs():
    from packages.benchmark.skillopt_matched_review import check_inputs

    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt") as f:
        raw = json.load(f)
    t = raw["plan"]["tasks"]["rental"]
    frozen = raw["frozen"]["rental"]
    run = raw["results"]["rental"]["official"]
    assert check_inputs(t, "official", run, frozen) == 64
    row = run["receipts"][28]
    msg = row["editor_input"]["messages"][1]
    original = msg["content"]
    for new, reason in [
        (
            original.replace('json_wrong["发运"', 'json_wrong["额外字段"', 1),
            "wrong feedback fields",
        ),
        (
            original + t["cases"]["D01"]["question"] + t["cases"]["D17"]["question"],
            "unexpected question",
        ),
    ]:
        msg["content"] = new
        row["request_sha256"] = study.digest(row["editor_input"])
        with pytest.raises(StopSearch, match=reason):
            check_inputs(t, "official", run, frozen)
    test = raw["results"]["rental"]["test"]
    test["receipts"][0]["request_sha256"] = "tampered"
    with pytest.raises(StopSearch, match="target fingerprint"):
        check_inputs(t, "test", test, frozen)
