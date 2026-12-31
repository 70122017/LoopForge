"""The real-data path remains entirely offline and bound to the published train IDs."""

import json
from collections import Counter

import pytest

from packages.benchmark.materials import digest
from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE
from scripts.spreadsheet_iteration import run
from tests.integration.test_spreadsheet_iteration import (
    check_native_evidence,
    check_outputs,
    records,
)


@pytest.mark.skipif(not DEFAULT_ARCHIVE.exists(), reason="offline public dataset not cached")
def test_public_split_prepared_before_launch(tmp_path):
    out = tmp_path / "public"
    summary = run(out, public_train=True, target_limit=0)
    assert summary["status"] == "interrupted"
    assert not summary["arms"]["direct"]["calls"]
    assert not (out / "audit.json").exists()
    manifest = json.loads((out / "manifest.json").read_text())
    assert len(manifest) == 12
    assert all(r["n_cases"] == 1 for r in manifest.values())
    assert json.loads((out / "data/split/test/items.json").read_text()) == []
    assert len(list((out / "data").rglob("*.xlsx"))) == 160
    assert not (out / "direct/frozen.json").exists()


def test_numeric_ids_are_not_prompt_markers(tmp_path):
    from packages.benchmark.spreadsheet_iteration import Simulation
    from packages.loop_core.budget import BudgetConfig

    tasks = {"111": {"partition": "development"}, "212": {"partition": "validation"}}
    sim = Simulation(
        tmp_path,
        tasks,
        BudgetConfig(),
        instructions={
            "111": "Store all 212 orders in the table.",
            "212": "Calculate yesterday's refunds.",
        },
    )
    sim.partition = "development"
    sim.log(
        "target",
        [{"role": "user", "content": "# Instruction\nStore all 212 orders in the table.\n"}],
        "",
    )
    assert sim.events[0]["tasks"] == ["111"]
    with pytest.raises(ValueError, match="non-development"):
        sim.log("analyst", ["system", "Calculate yesterday's refunds."], "")


@pytest.mark.skipif(not DEFAULT_ARCHIVE.is_file(), reason="offline public dataset not cached")
def test_real_train_full_execution(tmp_path):
    root = tmp_path / "real"
    summary = run(root, public_train=True)
    check_public_receipts(root, summary, tmp_path)


def check_public_receipts(root, summary, tmp_path):
    assert summary["status"] == "complete"
    assert summary["mode"] == "public_train_offline"
    assert summary["real_calls"] == summary["paid_cny"] == 0
    assert summary["test"] == {"status": "unmeasured", "trials": 0}
    data = root / "data"
    public = {item["id"]: item for item in json.loads((data / "items.json").read_text())}
    source = json.loads((data / "provenance.json").read_text())
    assert source["split"] == "train"
    assert len(source["files"]) == 160
    assert source["files"] == {
        path.relative_to(data).as_posix(): digest(path.read_bytes())
        for path in data.rglob("*.xlsx")
    }
    assert source["items_sha256"] == digest((data / "items.json").read_bytes())
    audit = json.loads((root / "audit.json").read_text())
    assert audit["count"] == audit["executed"] == audit["byte_identical"] == 80
    assert audit["reference_passed"] == audit["unchanged_failed"] == 80
    assert audit["invalid"] == audit["execution_failed"] == audit["unchanged_passed"] == 0
    assert {r["id"] for r in audit["rows"]} == set(public)
    for row in audit["rows"]:
        assert row["reference_ok"] and not row["unchanged_ok"]
        folder = data / public[row["id"]]["spreadsheet_path"]
        (initial,) = folder.glob("*init*.xlsx")
        copy = root / "controls" / row["output"]
        assert copy.read_bytes() == initial.read_bytes()
        assert digest(copy.read_bytes()) == row["output_sha"]
    cases = json.loads((root / "manifest.json").read_text())
    assert summary["public_train"] == {
        **{k: v for k, v in audit.items() if k != "rows"},
        "partitions": {"development": 4, "validation": 4, "regression": 4},
    }
    assert Counter(c["partition"] for c in cases.values()) == summary["public_train"]["partitions"]
    assert len({c["family"] for c in cases.values()}) == 12
    assert all(uid in public and not public[uid].get("exclude") for uid in cases)
    dev = {uid for uid, case in cases.items() if case["partition"] == "development"}
    baseline = []
    for arm, result in summary["arms"].items():
        requests = records(root / arm / "requests.jsonl")
        assert Counter(q["stage"] for q in requests) == result["calls"]
        original = []
        for req in requests:
            if req["stage"] == "target":
                question = req["messages"][1]["content"]
                assert [uid for uid in cases if public[uid]["instruction"] in question] == req[
                    "tasks"
                ]
                assert len(req["tasks"]) == 1
                raw = json.dumps(req["messages"], ensure_ascii=False)
                assert "[POST-EXECUTION VERIFICATION]" not in raw and "expected=" not in raw
                if req["cell_feedback"]:
                    assert req["tasks"][0] in dev
                if req["phase"] == "rollout" and req["step"] == 1:
                    original.append((req["request_sha"], req["reply_sha"]))
            else:
                assert set(req["tasks"]) <= dev
                assert not any(
                    public[uid]["instruction"] in message
                    for uid in set(cases) - dev
                    for message in req["messages"]
                )
        baseline.append(sorted(original))
        run_data = result["report"]["regression"]
        assert not run_data["issues"]
        assert run_data["coverage"]["valid_trials"] == run_data["coverage"]["planned_trials"]
        assert [r["selection_hard"] for r in result["tracks"]] == [0.5, 0.5, 1.0, 0.5]
        rounds = run_data["trajectory"]["rounds"]
        assert [r["attribution"]["lost_repairs"] for r in rounds] == [0, 2, 0, 2]
        assert run_data["research"]["after_second"] == 2
        assert run_data["research"]["passed"]["final"] == 4
        assert run_data["trajectory"]["best"]["continuous"] is False
        assert all(r["protected_changes"] == 0 for r in run_data["workbooks"].values())
    assert len(baseline) == 2 and len(baseline[0]) == 120 and baseline[0] == baseline[1]
    check_native_evidence((root, summary))
    check_outputs((root, summary), tmp_path)
