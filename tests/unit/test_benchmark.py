"""Offline benchmark acceptance and negative controls."""

import json
import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from packages.benchmark import execution, grading, reporting, runner
from packages.benchmark.__main__ import main
from packages.benchmark.execution import Meter, execute, fixture_plan, request_for
from packages.benchmark.materials import canonical, digest, freeze, load, versions
from packages.benchmark.worker import simulate

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "benchmark" / "offline.json"


@pytest.fixture
def frozen():
    return freeze(EXAMPLE)


def request(frozen, group="D", cid="p01", repeat=1):
    return request_for(frozen, versions(frozen)[group], frozen["cases"][cid], repeat)


def in_process(req):
    return simulate({**req.input, "prompt": req.artifact_content})


def denied(*args, **kwargs):
    pytest.fail("Unexpected external I/O or target execution")


def test_visible_input_no_solution_or_future(frozen, monkeypatch):
    req = request(frozen, "E", "p03")
    worker_input = req.input
    assert set(worker_input) == {"task", "repeat", "tools", "skill"}
    assert set(worker_input["task"]) == {"input", "rules", "output_schema", "task_type"}
    data = worker_input["task"]["input"]
    assert len(data["high"]) == len(data["low"]) == 7
    assert max(data["high"]) == 107 and min(data["low"]) == 94
    assert "closed_count" not in data
    for name in ("keys", "expected", "family_id", "case_id", "grader_id", "split", "group"):
        assert name not in canonical(worker_input)
    monkeypatch.setenv("LOOPFORGE_TEST_MODEL_API_KEY", "test-only-secret")
    actual = subprocess.run

    def spy(command, **kw):
        assert "-I" in command and "-S" in command
        assert kw["env"] == {} and not list(Path(kw["cwd"]).iterdir())
        assert json.loads(kw["input"]) == {**worker_input, "prompt": req.artifact_content}
        return actual(command, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    assert fixture_plan(req) == in_process(req)


def test_hand_checked_prices_and_exact_scoring(frozen):
    case = frozen["cases"]["p01"]
    answer = grading.reference_levels(case["public"]["input"])
    assert answer == {
        "support": [{"price": 98, "touches": 2}],
        "resistance": [{"price": 106, "touches": 2}],
    }
    response = {"status": "ok", "answer": answer, "tool_calls": []}
    key = frozen["keys"]["p01"]
    assert grading.grade(case, key, "direct", response)["passed"]
    answer["support"] *= 2
    score = grading.grade(case, key, "direct", response)
    assert not score["passed"]
    assert score["levels"]["support"]["tp"] == 1 and score["levels"]["support"]["fp"] == 1
    answer["support"] = [{"price": 98, "touches": 3}]
    assert not grading.grade(case, key, "direct", response)["passed"]
    for cid in ("p02", "p06"):
        assert grading.reference_levels(frozen["cases"][cid]["public"]["input"]) == {
            "support": [],
            "resistance": [],
        }
    assert reporting.task_metrics([])["support"]["f1"] is None


def test_forbidden_optional_required_and_recovery():
    inspect = {"name": "inspect", "params": {"source": "levels"}, "status": "ok"}
    verify = {"name": "verify", "params": {"unit": "tick"}, "status": "ok"}

    def tools(policy, calls):
        return grading.tool_grade("levels", policy, calls)

    assert tools("required", [verify])["passed"]
    assert tools("required", [inspect, verify])["passed"]
    assert not tools("required", [])["passed"]
    assert tools("forbidden", [])["passed"] and tools("optional", [])["passed"]
    assert not tools("forbidden", [inspect])["passed"]
    assert tools("required", None)["passed"] is None
    bad = {**verify, "params": {"unit": "wrong"}}
    assert "2:parameters" in tools("optional", [inspect, bad])["violations"]
    assert not tools("optional", [inspect, {**verify, "name": "unexpected"}])["passed"]
    failed = {**inspect, "status": "error"}
    assert not tools("optional", [failed])["passed"]
    assert tools("required", [failed, inspect, verify]) == {
        "passed": True,
        "retries": 1,
        "violations": [],
    }


def test_exact_known_pairs_and_missing_repetitions():
    keys = [("test", i) for i in range(5)]
    old = dict(zip(keys, [1, 0, 1, 0, 0]))
    new = dict(zip(keys, [1, 1, 0, 1, 0]))
    table = reporting.paired(old, new, keys)
    assert [table[k] for k in ("kept", "fixed", "regressed", "failed", "net_pp")] == [
        1,
        2,
        1,
        1,
        20,
    ]
    new.pop(keys[-1])
    table = reporting.paired(old, new, keys)
    assert table["missing"] == 1 and table["coverage"] == 0.8 and table["paired"] == 4
    assert reporting.paired({}, new, keys)["net_pp"] is None


def test_swapping_files_changes_observed_versions_not_group_identity(frozen):
    def observe(materials):
        captured = []

        def spy(req):
            captured.append((req.artifact_content, digest(req.input["skill"])))
            return in_process(req)

        meter = Meter(materials["config"])
        outputs = [execute(request(materials, g, "p05"), meter, spy) for g in "DE"]
        assert [o["loaded_skill_sha256"] for o in outputs] == [item[1] for item in captured]
        assert captured[0][0] == captured[1][0] == materials["prompts"]["P0"]
        assert outputs[0]["answer"] != outputs[1]["answer"]
        return captured, outputs

    before = observe(frozen)
    skills = frozen["skills"]
    skills["v1"], skills["v2"] = skills["v2"], skills["v1"]
    assert observe(frozen) == tuple(list(reversed(items)) for items in before)
    assert request(frozen, "B").artifact_content == frozen["prompts"]["P1"]


@pytest.mark.parametrize(
    "cid,repeat,state", [("p01", 1, True), ("p06", 1, False), ("m06", 3, None)]
)
def test_loading_evidence(frozen, cid, repeat, state):
    result = execute(request(frozen, "D", cid, repeat), Meter(frozen["config"]), in_process)
    assert result["skill_mounted"] and result["skill_read"] is state
    assert bool(result["loaded_skill_sha256"]) is bool(state)


@pytest.mark.parametrize("kind", ["family", "repeated", "hidden", "secret", "label", "folder"])
def test_reject_invalid_materials(tmp_path, kind):
    root = tmp_path / "sample"
    shutil.copytree(EXAMPLE.parent, root)
    dataset = load(root / "levels.json")
    first, last = dataset["cases"][0], dataset["cases"][-1]
    if kind == "family":
        last["family_id"] = first["family_id"]
    elif kind == "repeated":
        last["input"] = first["input"]
    elif kind == "hidden":
        first["input"]["expected_answer"] = "unexpected"
    elif kind == "secret":
        (root / "p0.md").write_text("Bearer mock-credential")
    elif kind == "label":
        key = load(root / "answers.json")
        key["p01"]["expected"]["support"][0]["price"] += 1
        (root / "answers.json").write_text(canonical(key))
    else:
        (root / "skills/v1/ref.md").symlink_to(root / "p0.md")
    (root / "levels.json").write_text(canonical(dataset))
    with pytest.raises(ValueError):
        freeze(root / "offline.json")


def test_additional_skill_file_is_hashed_and_cases_configurable(tmp_path):
    root = tmp_path / "sample"
    shutil.copytree(EXAMPLE.parent, root)
    original = versions(freeze(root / "offline.json"))
    (root / "skills/v2/guide.md").write_text("extra evidence")
    ds = load(root / "levels.json")
    ds["cases"].pop()
    (root / "levels.json").write_text(canonical(ds))
    f = freeze(root / "offline.json")
    assert runner.preview(f)["tasks"] == 165
    assert versions(f)["E"]["skill_sha256"] != original["E"]["skill_sha256"]
    assert versions(f)["D"] == original["D"]


@pytest.mark.parametrize("dimension", ["max_tokens", "max_calls", "max_seconds"])
def test_budget_mid_trial_and_no_new_worker(frozen, dimension):
    req = request(frozen)
    plan = in_process(req)
    first = plan["events"][0]
    first["elapsed_ms"] = 900
    plan["events"][1]["elapsed_ms"] = 500
    tokens = first["input_tokens"] + first["output_tokens"]
    cfg = {**frozen["config"], dimension: tokens if dimension == "max_tokens" else 1}
    meter = Meter(cfg)
    result = execute(req, meter, lambda _: plan)
    assert result["status"] == "budget_exceeded" and result["answer"] is None
    assert result["reason"] == dimension
    assert not grading.grade(frozen["cases"]["p01"], frozen["keys"]["p01"], "harness", result)[
        "passed"
    ]
    skipped = execute(req, meter, denied)
    assert skipped["status"] == "not_run" and skipped["reason"] == dimension
    assert meter.calls == (2 if dimension == "max_seconds" else 1)
    assert meter.elapsed_ms <= 1000
    if dimension == "max_tokens":
        assert meter.budget.state.tokens_used == tokens


def test_zero_coverage_and_missing_cost(tmp_path, frozen):
    frozen["config"]["max_tokens"] = 1
    summary = runner.run(frozen, tmp_path / "zero", in_process)
    assert summary["executed"] == summary["simulated_calls"] == 0
    for group in summary["groups"].values():
        assert group["cost"] is group["cost_per_success"] is group["pass_rate"] is None
        assert group["not_run"] == 36 and group["reasons"] == {"max_tokens": 36}
    assert summary["comparisons"]["D-C"]["missing"] == 36
    assert runner.replay(tmp_path / "zero") == summary


def test_live_disabled_even_with_fake_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(subprocess, "run", denied)
    monkeypatch.setenv("LOOPFORGE_TEST_MODEL_API_KEY", "do-not-print-this")
    assert main(["run", "--config", str(tmp_path / "absent"), "--live", "--confirm-cost"]) == 2
    path = tmp_path / "live.json"
    path.write_text('{"mode":"live"}')
    assert main(["run", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert err.count("unavailable") == 2 and "do-not-print-this" not in err
    assert main(["run", "--config", str(EXAMPLE), "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["tasks"] == 180 and plan["external_requests"] == 0


def test_full_run_replay_integrity_and_coverage(tmp_path, frozen, monkeypatch):
    out = tmp_path / "report"
    summary = runner.run(frozen, out, in_process)
    assert summary["planned"] == summary["executed"] == 180
    assert summary["simulated_calls"] == 369 and summary["external_requests"] == 0
    assert all(c["paired"] == 36 for c in summary["comparisons"].values())
    rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines()]
    assert len({(r["group"], r["case_id"], r["repeat"]) for r in rows}) == len(rows) == 180
    assert all(r["source"] == "offline_simulation" for r in rows)
    assert {r["score"]["reason"] for r in rows} >= {
        "format_error",
        "timeout",
        "tool_violation",
        "wrong_answer",
    }
    assert any(r["score"]["tools"]["retries"] == 1 and r["score"]["passed"] for r in rows)
    assert all(
        r["response"]["answer"]["status"] == "clarify" for r in rows if r["case_id"] == "m05"
    )
    assert all(g["cost"] is g["cost_per_success"] is None for g in summary["groups"].values())
    assert summary["groups"]["E"]["skill"] == {
        "mounted": 36,
        "read": 29,
        "not_read": 6,
        "unknown": 1,
    }
    with pytest.raises(FileExistsError):
        runner.run(frozen, out, in_process)
    monkeypatch.setattr(execution.subprocess, "run", denied)
    monkeypatch.setattr(runner, "execute", denied)
    frozen["cases"].clear()
    assert runner.replay(out) == summary
    for name in ("frozen.json", "results.jsonl", "summary.json", "report.md", "manifest.json"):
        file = out / name
        original = file.read_bytes()
        file.write_bytes(original + b" ")
        with pytest.raises(ValueError, match="(?i)checksum"):
            runner.replay(out)
        file.write_bytes(original)
    # Resealing the outputs must not bypass independent recomputation.
    rows[0]["score"]["passed"] = not rows[0]["score"]["passed"]
    (out / "results.jsonl").write_text("".join(canonical(r) + "\n" for r in rows))
    manifest = load(out / "manifest.json")
    manifest["files"]["results.jsonl"] = digest((out / "results.jsonl").read_bytes())
    (out / "manifest.json").write_text(canonical(manifest))
    (out / "manifest.sha256").write_text(digest((out / "manifest.json").read_bytes()))
    with pytest.raises(ValueError, match="trial differs"):
        runner.replay(out)
