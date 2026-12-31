"""Pinned SkillOpt training with synthetic Codex responses only."""

import socket
from concurrent.futures import ThreadPoolExecutor

import pytest

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import parse
from scripts import codex_skillopt as study
from scripts import codex_skillopt_review as audit


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected live execution or holdout access")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(study.probe, "answer", forbidden)
    monkeypatch.setattr(study, "live", forbidden)
    monkeypatch.setattr(study.data, "open_panel", forbidden)
    monkeypatch.setattr(study.data, "HOLDOUT", None)


def test_official_trainer_and_frozen_selection(tmp_path, monkeypatch):
    bundle, _, plan = study.prepare()
    dev, valid = plan["partitions"]["train"], plan["partitions"]["validation"]
    assert len(dev) == 16 and len(valid) == 12 and set(dev).isdisjoint(valid)
    assert {bundle.items[i].family for i in dev}.isdisjoint(bundle.items[i].family for i in valid)
    assert bundle.config.model == plan["model"] == "codex-subscription"
    params = {i: bundle.items[i].input["观测参数"] for i in dev + valid}
    prompts = {}
    simulate = study.simulate

    def observe(n, stage, parts, prompt):
        prompts[n] = (stage, prompt)
        return simulate(n, stage, parts, prompt)

    monkeypatch.setattr(study, "simulate", observe)
    out = tmp_path / "simulation"
    frozen = study.execute(out, fingerprint(plan), offline=True)
    result = parse((out / "training.json").read_text())
    assert frozen == parse((out / "frozen.json").read_text())
    assert frozen["offline"] and frozen["training_sha"] == fingerprint(result)
    native = result["native"]
    assert result["engine"] == "skillopt" and native["profile"] == "official_defaults"
    assert native["recipe"] == plan["profile"]["recipe"]
    assert native["recipe"]["skill_update_mode"] == "patch"
    epochs = native["trace"]["epochs"]
    assert [e["steps"] for e in epochs] == [[1], [2], [3], [4]]
    assert [e["slow_pairs"] for e in epochs] == [0, 16, 16, 16]
    assert [e["slow_action"] for e in epochs] == ["inject_placeholder"] + ["force_accept"] * 3
    versions = result["round_versions"]
    assert [s["parent"] for s in result["steps"]] == [0] + [v["working"] for v in versions[:-1]]
    assert all(set(s["development_ids"]) == set(dev) for s in result["steps"])
    gates = [e["detail"] for e in result["events"] if e["event"] == "gate"]
    assert gates and [g["action"] for g in gates] == [
        s["decision"] for s in result["steps"] if s["decision"] != "skip"
    ]
    assert frozen["best"] == native["best_origin"] != native["current_origin"] == frozen["current"]
    best = native["origins"][frozen["best"]]
    assert best == versions[-1]["best"] == result["milestones"]["final"]
    body = result["versions"][str(best)]
    assert frozen["body_sha"] == fingerprint(body)
    assert (out / "SKILL.md").read_text().split("\n---\n", 1)[1] == body + "\n"

    assert len(prompts) == frozen["sessions"] == sum(result["calls"].values()) <= 320
    assert sum(stage == "development" for stage, _ in prompts.values()) == 4 * 16 + 3 * 2 * 16
    threads = set()
    for i, (stage, prompt) in prompts.items():
        row = parse((out / f"{i:03}.json").read_text())
        assert row["status"] == "completed" and row["prompt_sha256"] == study.probe.digest(prompt)
        threads.add(row["thread_sha256"])
        present = {uid for uid, value in params.items() if value in prompt}
        if stage.startswith("edit-"):
            assert present.isdisjoint(valid) and "development_progress" not in prompt
            assert not stage.endswith("-direct")
        else:
            allowed = {"development": dev, "validation": valid}[stage]
            assert len(present) == 1 and present.issubset(allowed)
    assert len(threads) == len(prompts)
    request = audit.read(out / "plan.json")
    receipts = audit.turns(out)
    report = audit.review(request, result, frozen, receipts)
    assert report["offline"] and report["scope"] == "selection_only"
    assert report["best"] == frozen["best"]
    assert report["change"]["comparable"] == len(valid)
    assert len(report["rounds"]) == 4
    with pytest.raises(ValueError, match="incomplete"):
        audit.review(request, result, frozen, receipts[:-1])
    with pytest.raises(ValueError, match="repeated"):
        audit.review(request, result, frozen, [*receipts[:-1], receipts[-2]])
    receipts[0]["prompt_sha256"] = "invalid"
    with pytest.raises(ValueError, match="turns do not match"):
        audit.review(request, result, frozen, receipts)


def test_review_follows_native_cached_rejections(tmp_path, monkeypatch):
    simulate = study.simulate

    def repeat(n, stage, parts, prompt):
        ident, usage, response = simulate(n, stage, parts, prompt)
        if stage.endswith("slow_update"):
            response = '{"slow_update_content":""}'
        if stage == "validation" and "模拟修订2" in parts[0]:
            response = "{}"
        return ident, usage, response

    monkeypatch.setattr(study, "simulate", repeat)
    out = tmp_path / "repeated"
    frozen = study.execute(out, fingerprint(study.prepare()[2]), offline=True)
    training = audit.read(out / "training.json")
    assert [r["decision"] for r in training["steps"]] == ["accept_new_best"] + ["reject"] * 3
    expected = [r["validation_batch"] for r in training["steps"]]
    assert expected[1:] == [4, 4, 4]
    result = audit.review(audit.read(out / "plan.json"), training, frozen, audit.turns(out))
    assert [r["candidate_validation"] for r in result["rounds"]] == expected
    assert result["best_validation_batch"] == training["native"]["best_validation_batch"]


def test_reject_wrong_plan_or_reused_directory(tmp_path):
    with pytest.raises(ValueError, match="unconfirmed"):
        study.execute(tmp_path / "changed", "bad", offline=True)
    assert not (tmp_path / "changed").exists()
    with pytest.raises(FileExistsError):
        study.execute(tmp_path, fingerprint(study.prepare()[2]), offline=True)


def test_validation_questions_cannot_enter_development_or_reflection():
    bundle, bindings, _ = study.prepare()
    lane = study.CodexLane(bundle, bindings, "skill", "skillopt", study.SPEC, None)
    uid = lane.valid[0]
    with pytest.raises(ValueError, match="unapproved batch"):
        lane.batch(lane.versions[0], "development", [uid])
    with pytest.raises(ValueError, match="validation leakage"):
        lane.check_messages(["system", bundle.items[uid].input["观测参数"]])
    with pytest.raises(ValueError, match="non-development reference"):
        lane.reference(uid)


def test_batch_reservation_includes_editor_and_forbids_partial_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(study, "LIMIT", 2)
    pair = ["instruction", "question"]
    with ThreadPoolExecutor(1) as pool:
        model = study.Subscription(tmp_path, pool, lambda n, *_: (str(n), {}, "{}"))
        model.edit(1, "analyst", pair, None)
        with pytest.raises(ValueError, match="over-budget"):
            model.dispatch("development", [pair, pair])
        assert model.count == 1 and not (tmp_path / "002.json").exists()
        assert model.dispatch("validation", [pair]) == ["{}"]
        with pytest.raises(ValueError, match="over-budget"):
            model.edit(1, "merge", pair, None)
        assert model.count == 2


def test_repeated_turn_rejected_even_across_batches(tmp_path):
    with ThreadPoolExecutor(1) as pool:
        model = study.Subscription(tmp_path, pool, lambda *_: ("same", {}, "{}"))
        model.dispatch("development", [["s", "u"]])
        with pytest.raises(ValueError, match="duplicate"):
            model.dispatch("development", [["s", "u"]])


def test_subscription_archive_recovers_official_decisions_and_all_attempts():
    report = audit.replay()
    assert not report["offline"] and report["scope"] == "selection_only"
    assert report["attempts"] == 269
    assert report["sessions"] == 248 and report["without_receipt"] == 21
    assert report["calls"] == {"target": 232, "optimizer": 16}
    assert report["best"] == "step_0001" and report["current"] == "slow_update_epoch_04"
    assert [r["decision"] for r in report["rounds"]] == ["accept_new_best"] + ["skip"] * 3
    assert [b["passed"] for b in report["batches"] if b["partition"] == "validation"] == [
        7,
        12,
        12,
        12,
        12,
        12,
    ]
    assert report["change"]["fixed"] == 5 and report["change"]["harmed"] == 0
    assert not report["change"]["critical_losses"]
    assert len(report["slow_update_inputs"]) == 3
    assert all(
        r["identical_text"] and r["correct"] == [16, 16] for r in report["slow_update_inputs"]
    )


def test_unanswered_attempts_still_consume_the_limit(monkeypatch):
    tickets = audit.read(audit.ARCHIVE / "attempts.json")
    records = audit.read(audit.ARCHIVE / "receipts.json")
    with pytest.raises(ValueError, match="invalid reservation"):
        audit.check_attempts([t for t in tickets if t["status"] == "completed"], records)
    monkeypatch.setattr(study, "LIMIT", len(tickets) - 1)
    with pytest.raises(ValueError, match="over-budget"):
        audit.check_attempts(tickets, records)


def test_archive_seal_does_not_authorize_changed_source_or_new_execution():
    plan, training, frozen = [
        audit.read(audit.ARCHIVE / name)
        for name in ("plan.json", "training.json", "frozen.json")
    ]
    assert fingerprint(study.prepare()[2]) != plan["seal"]
    plan["plan"]["runtime"] = "changed"
    with pytest.raises(ValueError, match="unverified"):
        audit.review(plan, training, frozen, [])
    plan["seal"] = frozen["plan_sha"] = fingerprint(plan["plan"])
    with pytest.raises(ValueError, match="unverified"):
        audit.review(plan, training, frozen, [])
