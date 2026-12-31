"""Production optimizers and site scoring. All model I/O is deliberately scripted."""

import asyncio
import json
import shutil
import socket

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from apps.api.app.iteration_offline import ScriptedModel
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse
from packages.loop_core.budget import ResourceBudgetExhausted
from scripts.iteration_offline import EXAMPLE, simulate, summary


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("external network attempt")

    monkeypatch.setattr(socket.socket, "connect", blocked)


def run(root, out=None, seal=None):
    return asyncio.run(simulate(root, out, seal))


def read(root, filename):
    return parse((root / filename).read_text())


def change(root, **kw):
    path = root / "simulation.json"
    path.write_text(encode({**parse(path.read_text()), **kw}))


def test_preview_and_partition(tmp_path, monkeypatch):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    monkeypatch.setattr(ScriptedModel, "answer", lambda *_: pytest.fail("target in preview"))
    monkeypatch.setattr(ScriptedModel, "edit", lambda *_: pytest.fail("optimizer in preview"))
    p = run(root)
    assert p["partitions"] == {"train": 3, "validation": 4, "locked_test": 6}
    assert "校区" not in str(p) and "分馆" not in str(p) and p["external_calls"] == 0
    change(root, seed=9)
    with pytest.raises(ValueError, match="confirmation"):
        run(root, tmp_path / "result", p["seal"])
    assert not (tmp_path / "result").exists()
    records = (root / "dataset.jsonl").read_text().splitlines()
    records[-1] = encode({**parse(records[0]), "id": "q13", "family": "station"})
    records[-2] = encode({**parse(records[-2]), "family": "digital"})
    (root / "dataset.jsonl").write_text("\n".join(records))
    with pytest.raises(ValueError, match="同一输入"):
        run(root)


def test_real_engines_and_site(tmp_path, monkeypatch):
    out = tmp_path / "audit"
    original = ScriptedModel.answer
    calls = []

    def answer(self, request):
        raw = encode(request)
        assert "expected" not in raw and '办理方式": ' not in raw
        if "校区" in raw or "流动图书车" in raw or "驿站" in raw or "数字借阅" in raw:
            assert (out / "opened.json").exists()
            assert len(read(out, "frozen.json")["versions"]) == 2
        calls.append(fingerprint(request))
        return original(self, request)

    monkeypatch.setattr(ScriptedModel, "answer", answer)
    seal = run(EXAMPLE)["seal"]
    r = run(EXAMPLE, out, seal)
    assert r["acceptance_calls"] == 72 and r["external_calls"] == 0
    assert summary(out) == read(out, "summary.json")
    training = read(out, "training.json")
    heldout = [
        parse(row)["prompt"] for row in (EXAMPLE / "dataset.jsonl").read_text().splitlines()[3:]
    ]
    assert len(calls) == 72 + sum(
        v["calls"]["target"] for lanes in training.values() for v in lanes.values()
    )
    for target, lanes in training.items():
        data = r["targets"][target]
        assert data["unique_bodies"] == 3 and len(data["site_reports"]) == 2
        assert all(v["net"] == 0 and not v["harmed"] for v in data["vs_direct"].values())
        for engine, lane in lanes.items():
            assert [s["parent"] for s in lane["steps"]] == [0, 1, 1]
            assert [s["retained"] for s in lane["steps"]] == [1, 1, 3]
            rounds = r["assessments"][target][engine]["trajectory"]["rounds"]
            assert rounds[1]["proposal_version_id"] == 2
            assert rounds[2]["parent_version_id"] == 1
            assert rounds[2]["attribution"]["new_repairs"] == 4
            assert rounds[2]["attribution"]["new_harms"] == 0
            assert lane["milestones"] == {"original": 0, "first": 1, "second": 1, "final": 3}
            assert all(
                s["parent_sha"] == fingerprint(lane["versions"][str(s["parent"])])
                for s in lane["steps"]
            )
            assert all(t["request_sha"] == fingerprint(t["messages"]) for t in lane["edits"])
            messages = json.dumps(lane["edits"], ensure_ascii=False)
            assert not any(prompt in messages for prompt in heldout)
            assert "逾期自动释放" in messages and "wrong_value" in messages
            assert "柜台已备好" in messages and "预约排队期间" in messages
            assert "validation" not in str(lane["edits"][0]["response"])
            assert all(
                t["case"] not in {f"q{i:02}" for i in range(8, 14)}
                for b in lane["batches"]
                for t in b["trials"]
            )
            scores = data["scores"][engine]
            assert [
                scores["scores"][k]["passed"] for k in ("original", "first", "second", "final")
            ] == [4, 8, 8, 12]
            assert scores["after_second"] == 4 and scores["approval"] == "not_reviewed"
            assert scores["all_repeats_correct"]["final"] == 6
            assert scores["decision"] == "eligible_for_review" and scores["delivery"] is None
    gepa = training["prompt"]["gepa"]
    assert gepa["native"]["pool"] == [0, 1, 3] and gepa["steps"][1]["validation"] is None
    skill = training["skill"]["skillopt"]
    assert skill["native"]["accepted"] == 2 and skill["native"]["rejected"] == 1
    assert "Failure reason: json_mismatch" in str(skill["edits"])
    assert "score withheld" in str(skill["edits"])
    assert "last_rejected_actual" in str(training["skill"]["direct"]["edits"][-1])
    engine = create_engine(f"sqlite:///{out / 'simulation.sqlite'}")
    try:
        with Session(engine) as db:
            assert db.query(m.EvaluationPlan).count() == 4
            for target, data in r["targets"].items():
                for report in data["site_reports"]:
                    job = store.by_run(db, report["run_id"])
                    archive = store.read(db, job)
                    assert len(archive.trials) == 24 and job.result_sha == report["result_sha"]
                    assert db.get(m.Run, job.run_id).task.artifact_type.value == target
                    assert db.get(m.Run, report["source_iteration"]).phase == m.RunPhase.COMPLETED
                    assert all(t.key.case >= "q08" for t in archive.trials.values())
    finally:
        engine.dispose()
    with pytest.raises(FileExistsError):
        run(EXAMPLE, out, seal)
    training["prompt"]["gepa"]["milestones"]["final"] = 2
    (out / "training.json").write_text(encode(training))
    with pytest.raises(ValueError, match="receipt mismatch"):
        summary(out)


@pytest.mark.parametrize("scenario", ["tie", "harm", "relapse"])
def test_delivery_does_not_reselect(tmp_path, scenario):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    path = root / "dataset.jsonl"
    cases = [parse(line) for line in path.read_text().splitlines()]
    spec = read(root, "simulation.json")
    final = spec["outputs"][spec["edits"][-1]]
    # New expressions only on the held-out set. Same training replies and gates.
    for case in cases[7:]:
        status = case["input"]["状态"]
        if scenario == "harm" and status == "可领取":
            case["input"]["状态"] = "另行取书"
            final["另行取书"] = "放"
        elif scenario == "relapse" and status == "已过期":
            case["input"]["状态"] = "刚刚失效"
            spec["outputs"][spec["edits"][0]]["刚刚失效"] = "放"
        elif scenario == "tie":
            case["input"]["状态"] = "特殊" + status
    path.write_text("\n".join(encode(c) for c in cases))
    change(root, outputs=spec["outputs"])
    result = run(root, tmp_path / "result", run(root)["seal"])
    for target, lanes in result["assessments"].items():
        for arm, view in lanes.items():
            before = result["targets"][target]["scores"][arm]
            assert view["selection"]["snapshots"]["final"] == before["recommended"]
            assert view["delivery_risk"]["decision"] == before["decision"]
            if scenario == "harm":
                assert view["research"]["direction"] == "improved"
                assert view["delivery_risk"]["blockers"] == [
                    "no_new_wrong_answers",
                    "no_critical_loss",
                ]
    for data in result["targets"].values():
        for score in data["scores"].values():
            delta = score["vs_final"]["original"]
            assert score["recommended"] != score["snapshots"]["original"]
            if scenario == "relapse":
                assert score["first_repairs"] == {"fixed": 4, "relapsed": 4, "relapse_rate": 1}
                assert score["after_second"] == 0
            else:
                assert score["decision"] == "keep_original"
                assert score["delivery"] == score["snapshots"]["original"]
                if scenario == "harm":
                    assert (
                        delta["net"] == 4
                        and delta["harmed"] == 4
                        and len(delta["critical_losses"]) == 4
                    )
                else:
                    assert delta["net"] == delta["harmed"] == 0


@pytest.mark.parametrize("limit", ["target_limit", "edit_limit", "acceptance_limit"])
def test_budget_before_dispatch(tmp_path, limit, monkeypatch):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    change(root, **{limit: 1})
    out = tmp_path / "result"
    calls = []
    original = ScriptedModel.answer

    def answer(self, request):
        calls.append(encode(request))
        return original(self, request)

    monkeypatch.setattr(ScriptedModel, "answer", answer)
    with pytest.raises(ResourceBudgetExhausted):
        run(root, out, run(root)["seal"])
    assert read(out, "interrupted.json")["budget_exhausted"]
    assert not (out / "opened.json").exists() and not (out / "report.json").exists()
    assert not (out / "simulation.sqlite").exists() and not any("校区" in s for s in calls)
    if limit == "target_limit":
        assert not calls
    if limit == "acceptance_limit":
        assert (out / "frozen.json").exists()


@pytest.mark.parametrize("where", ["逾期自动释放", "分馆已备妥", "驿站预约"])
def test_incomplete_evidence_blocks_publication(tmp_path, monkeypatch, where):
    original = ScriptedModel.answer

    def drop(self, request):
        return None if where in encode(request) else original(self, request)

    monkeypatch.setattr(ScriptedModel, "answer", drop)
    out = tmp_path / "result"
    with pytest.raises((TypeError, ValueError), match="incomplete training|missing acceptance"):
        run(EXAMPLE, out, run(EXAMPLE)["seal"])
    assert not read(out, "interrupted.json")["published"]
    assert not (out / "simulation.sqlite").exists() and not (out / "report.json").exists()


def test_blind_reference_and_training_scope(tmp_path, monkeypatch):
    from apps.api.app.iteration_offline import Lane
    from packages.evaluation.evidence import development_batch, partition_plan

    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    path = root / "dataset.jsonl"
    rows = [parse(s) for s in path.read_text().splitlines()]
    for i, r in enumerate(rows):
        if i >= 3:
            r["expected"]["confidential"] = "private-gold"
    path.write_text("\n".join(encode(r) for r in rows))
    original = Lane.search

    async def checked(self):
        assert set(self.bundle.items) == set(self.bundle.tasks) == set(self.train + self.valid)
        assert len(self.bundle.items) == 7
        with pytest.raises(ValueError):
            self.question("q04")
        with pytest.raises(ValueError):
            self.reference("q04")
        plan = partition_plan(self.bundle.plan("imported"), self.bindings, "development")
        for ids in (["q01", "q01"], ["q04"], ["q13"], []):
            with pytest.raises(ValueError):
                development_batch(plan, ids)
        response = await original(self)
        assert "private-gold" not in encode(response["edits"])
        return response

    monkeypatch.setattr(Lane, "search", checked)
    result = run(root, tmp_path / "out", run(root)["seal"])
    for target in result["targets"].values():
        for score in target["scores"].values():
            assert score["decision"] == "keep_original"


def test_unmarked_business_simulation_uses_official_defaults(tmp_path):
    pack = shutil.copytree(EXAMPLE, tmp_path / "four-epoch")
    spec = read(pack, "simulation.json")
    assert spec.pop("skillopt_profile") == "legacy"
    (pack / "simulation.json").write_text(encode(spec))
    with pytest.raises(ValueError, match="普通步上限不足"):
        run(pack)
    change(
        pack, rounds=4, edits=[*spec["edits"], spec["edits"][-1]], target_limit=200, edit_limit=80
    )
    plan = run(pack)
    assert plan["skillopt_profile"] == "official_defaults"
    result = run(pack, tmp_path / "new", plan["seal"])
    assert result["external_calls"] == result["micro_cny"] == 0
    skill = read(tmp_path / "new", "training.json")["skill"]["skillopt"]
    assert skill["native"]["recipe"] == plan["skillopt_training"]["recipe"]
    epochs = skill["native"]["trace"]["epochs"]
    assert [e["slow_pairs"] for e in epochs] == [0, 3, 3, 3]
    assert [e["meta_used"] for e in epochs] == [False, False, True, True]
    assert skill["native"]["best_origin"] == "step_0003"
    assert skill["milestones"]["final"] == 3
    assert read(tmp_path / "new", "frozen.json")["versions"]["skill"]["skillopt"][
        "final"
    ] == fingerprint(skill["versions"]["3"])
