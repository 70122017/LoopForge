"""The public offline entry must exercise the pinned trainer and real workbook delivery."""

import json

import pytest

from scripts.spreadsheet_iteration import run


@pytest.fixture(scope="module")
def study(tmp_path_factory):
    out = tmp_path_factory.mktemp("xlsx") / "trial"
    run(out)
    return out, json.loads((out / "report.json").read_text())


def test_full_file_iteration(study):
    out, data = study
    assert data["status"] == "complete"
    for arm in ("direct", "skillopt"):
        result = data["arms"][arm]
        assert len(result["tracks"]) == 4
        assert result["tracks"][0]["decision"] == "accept_new_best"
        assert result["tracks"][1]["decision"] == "reject"
        assert result["tracks"][2]["decision"] == "accept_new_best"
        assert result["tracks"][3]["decision"] == "reject"
        assert result["report"]["regression"]
    assert (out / "skillopt/steps/step_0001/rollout/results.jsonl").is_file()


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_same_inputs_and_two_kinds_of_execution_feedback(study):
    root, data = study
    first = []
    for name in data["arms"]:
        requests = records(root / name / "requests.jsonl")
        original = [
            q
            for q in requests
            if q["phase"] == "rollout" and q["step"] == 1 and q["stage"] == "target"
        ]
        assert len(original) == 4
        first.append(sorted((q["request_sha"], q["reply_sha"]) for q in original))
        follow_ups = [q["messages"][-1]["content"] for q in original if len(q["messages"]) > 2]
        assert any("offline execution failure" in feedback for feedback in follow_ups)
        assert any("Summary!B2: your output" in feedback for feedback in follow_ups)
        assert not any("runner.py" in text and "/runner.py" in text for text in follow_ups)
        for q in requests:
            raw = json.dumps(q["messages"])
            assert str(root) not in raw and "skillopt-generated-" not in raw
            if q["stage"] == "target":
                assert "[POST-EXECUTION VERIFICATION]" not in raw and "expected=" not in raw
            else:
                assert not any(
                    s in raw for s in ("val_total", "val_count", "reg_total", "reg_count")
                )
    assert first[0] == first[1]


def test_real_edits_and_trajectory_evidence(study):
    check_native_evidence(study)


def check_native_evidence(study):
    root, data = study
    native = data["arms"]["skillopt"]
    events = native["feedback"]
    reflections = [q for q in events if q["stage"] == "analyst"]
    assert len(reflections) == 6 and all(q["verification"] for q in reflections)
    assert {q["failure_reason"] for q in reflections} == {True, False}
    assert [q["step"] for q in events if q["stage"] == "merge"] == [2, 3]
    assert all(
        q["suggestion_sources"] == ["failure", "success"] and not q["verification"]
        for q in events
        if q["stage"] == "merge"
    )
    assert native["stages"]["meta_skill"] == native["stages"]["slow_update"] == 3
    for step in native["tracks"]:
        directory = root / "skillopt/steps" / f"step_{step['round']:04d}"
        rec = json.loads((directory / "step_record.json").read_text())
        assert rec["edit_apply_summary"]["applied"] == 1
        assert (step["decision"], step["selection_hard"]) == (rec["action"], rec["selection_hard"])
    assert native["selection"]["current_origin"] == "slow_update_epoch_04"
    assert native["selection"]["best_origin"] == "step_0003"
    assert native["tracks"][1]["parent"] != native["tracks"][0]["best"]
    assert native["tracks"][2]["parent"] == native["tracks"][1]["working"]


def test_no_false_delivery_from_official_full_score(study):
    root, data = study
    for name, run_data in data["arms"].items():
        baseline = run_data["report"]["baseline"]
        assert baseline["development"]["wrong"] == baseline["validation"]["wrong"] == 2
        evidence = run_data["report"]["regression"]
        assert not evidence["issues"] and "delivery_risk" not in evidence
        assert evidence["coverage"]["valid_trials"] == evidence["coverage"]["planned_trials"]
        best = run_data["tracks"][-1]["best"]
        seed = evidence["workbooks"][data["seed"]]
        assert (seed["hard_mean"], seed["soft_mean"]) == (0, 0.5)
        recommendation = evidence["workbooks"][best]
        assert recommendation["hard_mean"] == 1
        assert recommendation["protected_changes"] == 4
        rounds = evidence["trajectory"]["rounds"]
        assert rounds[1]["attribution"]["lost_repairs"] == 1
        assert rounds[3]["attribution"]["lost_repairs"] == 1
        assert evidence["research"]["after_second"] == 1
        assert evidence["trajectory"]["best"]["continuous"] is False
        assert data["test"] == {"status": "unmeasured", "trials": 0}
        assert len(records(root / name / "requests.jsonl")) == sum(run_data["calls"].values())
    direct = data["arms"]["direct"]["tracks"]
    assert direct[1]["proposal"] == direct[3]["proposal"]
    assert not (root / "direct/4/selection_eval").exists()


@pytest.mark.parametrize(
    ("targets", "edits", "role", "used"),
    [
        (1, 48, "target", 0),  # baseline cannot start
        (4, 48, "target", 4),  # exhaustion inside a multi-turn retry
        (128, 0, "direct", 0),  # no editor slot
        (38, 48, "target", 38),  # upstream catches the final revalidation error
    ],
)
def test_budget_stop_does_not_become_evidence(tmp_path, targets, edits, role, used):
    out = tmp_path / "stop"
    data = run(out, target_limit=targets, edit_limit=edits)
    assert data["status"] == "interrupted"
    assert data["reason"] == ("max_target_calls" if edits else "max_optimizer_calls")
    arm = "skillopt" if targets == 38 else "direct"
    assert data["arms"][arm]["calls"].get(role, 0) == used
    assert not (out / arm / "frozen.json").exists()
    for name, result in data["arms"].items():
        assert not (out / name / "regression").exists()
        assert result["report"]["regression"]["research"]["direction"] is None
    with pytest.raises(FileExistsError):
        run(out)


def test_all_outputs_rescore_and_rebuild(study, tmp_path):
    check_outputs(study, tmp_path)


def check_outputs(study, tmp_path):
    """Read back files and provenance, independently of the in-memory trainer and mocks."""
    import importlib.util

    from packages.benchmark.materials import digest
    from packages.benchmark.native_reproduction.__main__ import extract
    from packages.evaluation.comparison import fingerprint
    from packages.evaluation.spreadsheet_report import report

    root, data = study
    env = extract("skillopt", tmp_path) / "skillopt/envs/spreadsheetbench"
    spec = importlib.util.spec_from_file_location("pinned_evaluator", env / "evaluator.py")
    evaluator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evaluator)
    metadata = json.loads((root / "manifest.json").read_text())
    tasks = {
        r["id"]: r
        for part in ("split/train", "split/val", "regression")
        for r in json.loads((root / "data" / part / "items.json").read_text())
    }
    assert set(tasks) == set(metadata)
    assert json.loads((root / "data/split/test/items.json").read_text()) == []
    for arm, result in data["arms"].items():
        path = root / arm
        frozen = json.loads((path / "frozen.json").read_text())
        assert {fingerprint(v) for v in frozen["bodies"].values()} == frozen["bodies"].keys()
        requests = records(path / "requests.jsonl")
        for r in requests:
            assert fingerprint(r["messages"]) == r["request_sha"]
            assert fingerprint(r["reply"]) == r["reply_sha"]
        original_trials = []
        for row in records(path / "trials.jsonl"):
            item = tasks[row["id"]]
            folder = root / "data" / item["spreadsheet_path"]
            trial = root / row["trace"]
            assert (
                (trial / "target_system_prompt.txt")
                .read_text()
                .endswith(frozen["bodies"][row["body_sha"]].strip())
            )
            if row["phase_name"] == "rollout":
                assert row["body_sha"] == result["tracks"][row["step"] - 1]["parent"]
            if row["phase_name"] == "selection_eval":
                assert row["body_sha"] == result["tracks"][row["step"] - 1]["proposal"]
            for grade, file in zip(row["cases"], row["file_reviews"], strict=True):
                no = grade["no"]
                product = trial / f"{no}_pred.xlsx"
                # The official archive and synthetic examples use different filenames.
                sources = {digest(p.read_bytes()): p for p in folder.glob("*.xlsx")}
                pair = metadata[row["id"]]["files"][no]
                source = sources[pair["input_sha"]]
                gold = sources[pair["answer_sha"]]
                for file_path, role in ((product, "output"), (source, "input"), (gold, "answer")):
                    assert digest(file_path.read_bytes()) == file[role + "_sha"]
                position = item["answer_position"]
                if item.get("answer_sheet") and "!" not in position:
                    position = f"{item['answer_sheet']}!{position}"
                assert evaluator.compare_workbooks(gold, product, position) == (
                    grade["ok"],
                    grade["reason"],
                )
                assert (
                    evaluator.compare_workbooks(source, product, item["protected_position"])[0]
                    == file["protected_ok"]
                )
            if (
                row["partition"] == "regression"
                or row["phase_name"] == "selection_eval_baseline"
                or (row["phase_name"] == "rollout" and row["step"] == 1)
            ):
                original_trials.append(row)
        saved = result["report"]
        rebuilt = report(
            cases=metadata,
            seed=data["seed"],
            tracks=frozen["tracks"],
            rows=original_trials,
            training_cost=saved["regression"]["research"]["training_cost"],
            budget_preview=saved["baseline"]["budget_preview"],
        )
        assert json.loads(json.dumps(rebuilt)) == saved


@pytest.mark.parametrize("canary", ["[val_canary]", "trace with reg_canary"])
def test_leaked_feedback_cannot_be_swallowed_by_upstream_fallback(tmp_path, canary):
    from packages.benchmark.spreadsheet_iteration import ANCHOR, Simulation
    from packages.loop_core.budget import BudgetConfig

    transport = Simulation(
        tmp_path,
        {
            "val_canary": {"partition": "validation"},
            "reg_canary": {"partition": "regression"},
        },
        BudgetConfig(),
    )
    transport.step, transport.parent = 1, ANCHOR
    with pytest.raises(ValueError, match="non-development"):
        transport.edit("system", canary, stage="analyst")
    assert not transport.events and isinstance(transport.stop, ValueError)
    with pytest.raises(ValueError, match="non-development"):
        transport.edit("system", "unrelated", stage="analyst")
