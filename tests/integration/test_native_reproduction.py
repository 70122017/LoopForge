"""Independent protocol checks, plus deliberate drift against the isolated launchers."""

import json
from pathlib import Path

import pytest

from packages.benchmark.native_reproduction import __main__ as native
from packages.benchmark.native_reproduction.worker import compare, deny_external
from packages.optimizers import skillopt_runtime


def profile(name):
    return json.loads((native.HERE / f"{name}.json").read_text())


def test_paper_gepa_profiles_and_original_control_flow(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-the-worker")
    config = profile("gepa")["config"]
    budgets = {
        "HotpotQABench": 6871,
        "hoverBench": 7051,
        "Papillon": 2426,
        "IFBench": 3593,
        "LiveBenchMathBench": 1839,
        "AIMEBench": 1839,
    }
    traces = native.verify("gepa")
    assert set(traces) == {
        f"{b}/{m}/{v}"
        for b in budgets
        for m in ("qwen3-8b", "gpt-41-mini")
        for v in ("GEPA", "GEPA-MERGE")
    }
    for run, trace in traces.items():
        bench, model, variant = run.split("/")
        spec = config["runs"][run]
        opt = config["optimizers"][variant]
        assert spec["max_metric_calls"] == budgets[bench]
        assert spec["arguments"]["seed"] == 0
        assert spec["arguments"]["use_cache_from_opt"] == "MIPROv2-Heavy"
        assert config["models"][model]["max_tokens"] == 16384
        assert config["models"][model]["num_retries"] == 0
        assert opt["launcher"]["launch_arbor"] and not trace["launch_arbor"]
        assert opt["init"]["track_scores_on"] == opt["init"]["set_for_merge_minibatch"] == "val"
        assert opt["init"]["num_dspy_examples_per_gepa_step"] == 3
        assert not opt["init"]["run_linearized_gepa"]
        assert trace["evals"] >= budgets[bench]
        assert trace["over_threshold"] < config["fixture_shapes"][bench][1] + 6
        assert 0 < trace["winner"] < trace["programs"]
        assert bool(trace["merge_attempts"]) == (variant == "GEPA-MERGE")
        if variant == "GEPA-MERGE" and bench == "hoverBench":
            assert trace["merged"] > 0


@pytest.mark.skipif(
    not skillopt_runtime.ARCHIVE.exists(), reason="requires the pinned SkillOpt source archive"
)
def test_skillopt_official_manifests_and_scheduler(monkeypatch):
    monkeypatch.setenv("TARGET_MODEL", "not-for-the-worker")
    config = profile("skillopt")["config"]
    base = config["common"]
    assert (base["num_epochs"], base["batch_size"], base["minibatch_size"]) == (4, 40, 8)
    assert base["optimizer_model"] == base["target_model"] == "gpt-5.5"
    assert base["skill_update_mode"] == "patch" and base["lr_scheduler"] == "cosine"
    assert (
        base["use_meta_skill"]
        and base["use_slow_update"]
        and not base["use_skill_aware_reflection"]
    )
    sizes = {
        "alfworld": (39, 18, 134),
        "searchqa": (400, 200, 1400),
        "docvqa": (107, 53, 374),
        "livemathematicianbench": (35, 17, 125),
        "officeqa": (50, 24, 172),
        "spreadsheetbench": (80, 40, 280),
    }
    traces = native.verify("skillopt")
    assert set(traces) == set(sizes)
    for name, trace in traces.items():
        train, val, test = sizes[name]
        batches = [40] * (train // 40) + ([train % 40] if train % 40 else [])
        assert trace["train_batches"] == batches * 4
        assert trace["actions"] == ["accept_new_best"] + ["reject"] * (trace["steps"] - 1)
        edits = trace["edit_budget"]
        assert edits == sorted(edits, reverse=True) and set(edits) == {2, 3, 4}
        assert trace["meta_calls"] == 3 and trace["slow_pairs"] == [20] * 3
        assert trace["meta_steps"] > 0
        assert trace["eval_counts"]["selection_eval_baseline"] == val
        assert trace["eval_counts"]["test_eval"] == test
    assert sum(t["steps"] for t in traces.values()) == 76
    assert sum(t["minibatches"] for t in traces.values()) == 370


@pytest.mark.parametrize(
    "engine,section,field,value",
    [
        ("gepa", ["runs", "AIMEBench/qwen3-8b/GEPA"], "max_metric_calls", 32),
        ("gepa", ["optimizers", "GEPA-MERGE", "init"], "use_merge", 1),
        ("skillopt", ["common"], "lr_scheduler", "constant"),
        ("skillopt", ["tasks", "docvqa", "sizes"], "val", 54),
    ],
)
def test_launcher_blocks_drift_before_training(monkeypatch, engine, section, field, value):
    if engine == "skillopt" and not skillopt_runtime.ARCHIVE.exists():
        pytest.skip("requires the pinned SkillOpt source archive")
    data = profile(engine)
    leaf = data["config"]
    for part in section:
        leaf = leaf[part]
    leaf[field] = value
    read = Path.read_text

    def changed(path, *a, **kw):
        if path == native.HERE / f"{engine}.json":
            return json.dumps(data)
        return read(path, *a, **kw)

    monkeypatch.setattr(Path, "read_text", changed)
    with pytest.raises(RuntimeError, match=field):
        native.verify(engine)


def test_unknown_missing_keys_and_incomplete_trace():
    for obj in ({}, {"n": 3, "extra": 1}):
        with pytest.raises(ValueError, match="keys"):
            compare({"n": 3}, obj)
    with pytest.raises(ValueError, match="actions"):
        compare({"actions": [1, 2]}, {"actions": [1]})


def test_pinned_source_required_before_import(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "HERE", tmp_path)
    (tmp_path / "gepa-source.zip").write_bytes(b"invalid")
    with pytest.raises(ValueError, match="checksum"):
        native.extract("gepa", tmp_path)
    assert not (tmp_path / "source").exists()
    monkeypatch.setattr(skillopt_runtime, "ARCHIVE", tmp_path / "missing.zip")
    with pytest.raises(ValueError, match="SkillOpt"):
        native.extract("skillopt", tmp_path)


def test_worker_denies_external_io():
    for event in (
        "socket.connect",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    ):
        with pytest.raises(RuntimeError, match="offline-only"):
            deny_external(event, ())
