"""P3 uses scripted OpenCode actions, no model provider or uploaded answers."""

from pathlib import Path

import pytest

from packages.evaluation.agent_delivery import digest
from packages.evaluation.dimensions import agent_evidence
from scripts import skill_runtime as runtime

PACK = Path("examples/agent-execution/store-roster")


def test_optional_workspace_verifier(tmp_path):
    runtime.stage(
        tmp_path,
        "test-roster",
        "example",
        [("one", True, "task", b"{}", {"n": 1})],
        snapshot=True,
        workspace_audit=True,
    )
    grader = (tmp_path / "test-roster/evals/grader.py").read_text()
    assert "workspace.json" in grader and "delivery.sha256" in grader


def test_proven_missing_file_not_a_correct_reply():
    record = {
        "case": "one",
        "events": [
            {"tool": "read", "file": "input/one/request.json", "allowed": True, "success": True}
        ],
        "reward": {"input_preserved": 1, "correct_file": 0, "overall": 0},
        "error": None,
        "blocked": [],
        "trace_sha": digest("trace"),
        "positive": False,
    }
    info = {
        "trace_sha": record["trace_sha"],
        "actions": [["read", 1]],
        "final_text": '{"n":1}',
        "file_sha256": None,
        "workspace": {"complete": True, "result_sha256": None, "result_present": False},
    }
    ev = agent_evidence(record, info, available=False)
    assert ev.delivery["status"] == "missing_file"
    assert ev.answer is None
    for bad in (
        None,
        {},
        {"complete": False, "result_present": False},
        {"complete": True, "result_present": True},
    ):
        with pytest.raises(ValueError):
            agent_evidence(record, {**info, "workspace": bad}, available=False)


@pytest.mark.parametrize(
    ("grades", "status"),
    [
        ([False, True], "recovered"),
        ([False, False], "unresolved"),
        ([True, False], "regressed"),
        ([False, True, False], "relapsed"),
        ([True], "clean"),
        ([], "no_file"),
    ],
)
def test_actual_recovery_not_any_change(grades, status):
    from packages.evaluation.agent_outcomes import trajectory

    assert trajectory(grades) == status


PROOF = Path("docs/checkpoints/2026-12-31/agent-execution-01")


def captured():
    from scripts.agent_execution import prepare
    from scripts.skill_dimensions import load

    return (*prepare(PACK), load(PROOF / "agent.json"), load(PROOF / "replies.json"))


def test_replay_real_harbor_without_model_or_runtime(tmp_path, monkeypatch):
    from scripts import agent_execution as cli
    from scripts.skill_dimensions import load

    monkeypatch.setattr(cli, "sandbox", lambda *_: pytest.fail("unexpected live execution"))
    for target in ("first", "again"):
        cli.main([str(PACK), "--replay", str(PROOF), "--out", str(tmp_path / target)])
    for name in ["report.json", "trials.json"]:
        assert (tmp_path / "first" / name).read_bytes() == (tmp_path / "again" / name).read_bytes()
        assert (tmp_path / "first" / name).read_bytes() == (PROOF / name).read_bytes()
    report = load(tmp_path / "first/report.json")
    rows = load(tmp_path / "first/trials.json")
    assert report["complete"] and report["valid"] == report["received"] == len(rows) == 44
    assert report["independent_tasks"] == 11
    assert report["offline"] == {"external_calls": 0, "micro_cny": 0}
    assert report["transport"] == "scripted_loopback"
    assert report["local_gateway_calls"] == sum(r["execution"]["actions"] + 1 for r in rows)
    o = report["outcomes"]
    assert o["reset_verified"] == 44 and o["workspace_changes"] == 0
    assert o["official_passes"] == 28
    assert o["write_outcomes"] == {
        "no_file": 4,
        "clean": 16,
        "regressed": 4,
        "unresolved": 8,
        "recovered": 12,
    }
    assert o["protected_incidents"] == 16 and o["protected_restored"] == 12
    assert o["protected_unresolved"] == 4
    assert o["initially_wrong"] == 20 and o["correction_rate"] == 0.6
    assert o["tool_recovery_opportunities"] == 8 and o["tool_recovered"] == 4
    assert o["reply_vs_file"] == {"conflict": 4, "missing_file": 4, "full_match": 36}
    assert report["arms"]["C"]["routing"] is None
    d = report["arms"]["D"]
    assert d["routing"]["missed"] == d["routing"]["false_trigger"] == 2
    assert d["routing"]["loaded"] == 14 and d["routing"]["not_triggered"] == 4
    assert d["by_trigger"]["should_not_load"]["tool_recovery_opportunities"] == 0
    assert d["by_trigger"]["should_not_load"]["tool_recovery_rate"] is None
    assert d["delivery"]["consistent_but_incorrect"] == 6
    assert d["delivery"]["conflict_but_correct"] == 2
    for r in rows:
        uid = r["key"]["case"]
        if uid == "s02":
            assert r["protected"]["restored"] == ["北岚西店"]
            assert r["writes"][1]["fixed"] == ["北岚西店"]
        if uid == "s03":
            assert r["protected"]["remaining"] == ["星港店"]
            assert r["execution"]["changed_after_read"] and not r["file_correct"]
        if uid == "s04":
            assert "生效次数" in r["protected"]["restored"]
        if uid == "s05":
            assert r["writes"][1]["lost"] == ["南荻店"]
        if uid == "s06":
            assert r["execution"]["recovered"] == 1 and r["status"] == "clean"
        if uid == "s07":
            assert r["execution"]["recovered"] == 0 and r["execution"]["readback"] == "not_read"
        if uid == "s08":
            assert r["file_correct"] and r["delivery"]["status"] == "conflict"
        if uid == "s11":
            assert (
                r["status"] == "no_file"
                and not r["file_correct"]
                and not r["protected"]["assessed"]
            )


@pytest.mark.parametrize(
    "damage",
    [
        "duplicate",
        "label",
        "turn",
        "log",
        "input",
        "draft",
        "snap",
        "grade",
        "usage",
        "source",
        "old_file",
        "wrong_skill",
        "absent",
        "result",
    ],
)
def test_missing_stale_or_mismatched_evidence(damage):
    from scripts.agent_execution_report import audit

    bundle, plan, fixtures, scripts, data, replies = captured()
    r = next(r for r in data["records"] if r["case"] == "s02" and r["arm"] == "A")
    info = replies[runtime.trial_id(r)]
    if damage == "duplicate":
        data["records"].append(r)
    if damage == "label":
        r["positive"] = False
    if damage == "turn":
        info["actions"][1][1] = 1
    if damage == "log":
        info["trace_sha"] = "0" * 64
    if damage == "input":
        info["input_digests"] = {}
    if damage == "draft":
        info["read_digests"]["2"] = "0" * 64
    if damage == "snap":
        info["workspace"]["complete"] = False
    if damage == "grade":
        r["reward"]["correct_file"] = r["reward"]["overall"] = 0
    if damage == "usage":
        data["usage"][0]["input"] = 1234
    if damage == "source":
        data["mode"] = "deepseek"
    if damage == "old_file":
        info["initial"]["result_present"] = True
    if damage == "wrong_skill":
        info["initial"]["skill_present"] = True
    if damage == "absent":
        del replies[runtime.trial_id(r)]
    if damage == "result":
        info["workspace"]["result_sha256"] = digest("different")
    with pytest.raises(ValueError):
        audit(bundle, plan, fixtures, scripts, data, replies)


def test_independent_state_and_idempotency_labels():
    from packages.evaluation.skill_bundle import Bundle
    from scripts.agent_execution import prepare

    bundle = Bundle(PACK)
    scenarios = prepare(PACK)[3]
    for case in bundle.items.values():
        initial = case.input["initial"]
        updated = initial.copy()
        order = case.input["变更单"]
        if case.should_trigger and order["单号"] not in case.input["已生效单号"]:
            updated[order["目标门店"]] = order["申请时段"]
            updated["生效次数"] += 1
        assert updated == case.expected
        assert set(scenarios[case.id].protected) == {
            k for k, v in initial.items() if updated[k] == v
        }


def test_extra_file_or_replaced_input_does_not_rewrite_official_grade():
    from scripts.agent_execution_report import audit

    bundle, plan, fixtures, scripts, data, replies = captured()
    snapshot = replies["store-roster/A/s01/1"]["workspace"]
    snapshot.update(
        extra_files=1, skills_dir=False, input_sha256=digest("replaced"), input_preserved=False
    )
    report, rows = audit(bundle, plan, fixtures, scripts, data, replies)
    (hit,) = [r for r in rows if r["workspace"]["unexpected_change"]]
    assert hit["file_correct"] and hit["reward"]["overall"] == 1
    assert hit["input_verifier_disagreement"]
    assert hit["workspace"]["extra_files"] == 1 and hit["workspace"]["input_changed"]
    assert hit["workspace"]["skills_dir_removed"]
    assert report["outcomes"]["workspace_changes"] == 1
    assert report["outcomes"]["official_passes"] == 28


def test_valid_file_after_input_damage_separate_from_official_overall():
    from scripts.agent_execution_report import audit

    bundle, plan, fixtures, scripts, data, replies = captured()
    uid = "store-roster/A/s01/1"
    replies[uid]["workspace"].update(input_sha256=None, input_preserved=False)
    record = next(r for r in data["records"] if runtime.trial_id(r) == uid)
    record["reward"].update(input_preserved=0, overall=0)
    report, rows = audit(bundle, plan, fixtures, scripts, data, replies)
    (row,) = [r for r in rows if r["workspace"]["unexpected_change"]]
    assert row["file_correct"] and not row["reward"]["overall"]
    assert report["outcomes"]["official_passes"] == 27 and not row["input_verifier_disagreement"]


def test_read_only_replay_rejects_tampered_receipts_or_pack(tmp_path):
    import shutil

    from scripts.agent_execution_report import replay

    altered = tmp_path / "altered"
    shutil.copytree(PROOF, altered)
    with (altered / "agent.json").open("a") as f:
        f.write(" ")
    with pytest.raises(ValueError, match="source or plan"):
        replay(PACK, altered, tmp_path / "bad")
    changed = tmp_path / "pack"
    shutil.copytree(PACK, changed)
    with (changed / "SKILL.md").open("a") as f:
        f.write("changed")
    with pytest.raises(ValueError, match="source or plan"):
        replay(changed, PROOF, tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_combined_fault_and_draft_uses_eight_local_steps():
    from scripts.agent_execution import actions, prepare
    from scripts.agent_execution_report import check_trace

    b, _, f, s = prepare(PACK)
    spec = s["s02"].model_copy(update={"read_missing": True})
    path = "input/s02/request.json"
    steps, reply = actions(path, b.name, f["s02"], spec)
    assert len(steps) + 1 == 8
    events = []
    turns = []
    for i, (tool, params) in enumerate(steps):
        turns.append([tool, i + 1])
        events.append(
            {
                "tool": tool,
                "allowed": True,
                "file": params.get("filePath"),
                "content": params.get("content"),
                "target": True,
                "body_verified": True,
                "success": i != 2,
            }
        )
    info = {
        "actions": turns,
        "input_digests": {"0": digest("source")},
        "read_digests": {"4": digest(spec.draft), "6": digest(f["s02"].answer)},
        "final_text": reply,
    }
    check_trace(
        {"events": events, "calls": 8, "blocked": [], "error": None},
        info,
        steps,
        reply,
        digest("source"),
    )
