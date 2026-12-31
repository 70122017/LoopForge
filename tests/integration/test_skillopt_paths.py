"""Run the real API and an isolated, direct ReflACTTrainer on the same synthetic task."""

import json
import subprocess
import sys

import pytest

from packages.benchmark.materials import digest, load
from packages.optimizers import check_skillopt
from tests.integration.skillopt_reference import ROOT, TITLE, Script
from tests.integration.test_web_skillopt import NEW, OLD, Models, payload

pytest_plugins = ["tests.integration.test_web_skillopt"]
ARCHIVE = ROOT / "docs/checkpoints/2026-12-23/skillopt-paths.json"
SCENARIOS = (
    "inherit",
    "veto",
    "reject",
    "empty",
    "truncated",
    "budget",
    "protected",
    "locked",
    "merge",
)


def website(body, script, site, monkeypatch):
    from apps.api.app.models import Candidate

    _, factory, _, execute = site
    monkeypatch.setattr(Models, "__call__", lambda self, request: script.http(request))
    _, summary, report = execute(body)
    usage = script.receipt()
    actual = report["resource_consumption"]
    assert actual["target_calls"] == usage["target"] + usage["locked"]
    assert actual["optimizer_calls"] == usage["optimizer"]
    assert actual["total_tokens"] == usage["simulated_tokens"]
    trace = report["candidate_comparison"]["search"]
    with factory() as db:
        texts = {r.id: r.artifact_version.content for r in db.query(Candidate)}
    texts[None] = body["prompt_content"]
    scores = {(b["candidate_id"], b["partition"]): b["scores"] for b in trace["batches"]}
    retained = None
    steps = []
    for attempt in trace["attempts"]:
        assert attempt["parent_candidate_id"] == retained
        parent = retained
        cid = attempt.get("candidate_id")
        if attempt["decision"] == "accepted":
            retained = cid
        steps.append(
            {
                "parent": texts[parent],
                "candidate": texts[cid] if cid else None,
                "edits": attempt.get("edits", []),
                "edit_statuses": attempt.get("edit_statuses", []),
                "learning_rate": attempt.get("lr_decision", {}).get("learning_rate"),
                "development": scores[parent, "train"],
                "validation": scores.get((cid, "validation")) if cid else None,
                "candidate_development": scores.get((cid, "train")) if cid else None,
                "action": attempt.get("upstream_action"),
                "decision": attempt["decision"],
                "feedback": attempt.get("feedback_received"),
                "gap": attempt.get("gap"),
                "retained": texts[retained],
            }
        )
    return {
        "baseline_validation": scores[None, "validation"],
        "steps": steps,
        "retained": texts[retained],
        "stop": report["stop_reason_detail"],
        "recommendation": summary["recommendation"],
        "delivered": report["recommended_content"] or body["prompt_content"],
        "passed": summary["locked_test_passed"],
        "usage": usage,
    }


def compare_requests(body, direct, web, scenario):
    # Compare messages at the model boundary, not just the trace's feedback flag.
    a, b = direct["usage"]["calls"], web["usage"]["calls"]
    assert a[:7] == b[:7]
    assert direct["baseline_validation"] == web["baseline_validation"] == [1, 0, 0]
    assert direct["usage"]["locked"] == 0
    if web["passed"] is not None:
        locked = [q["question"] for q in body["test_cases"] if q["partition"] == "locked_test"]
        assert [c["user"] for c in b[-4:]] == locked * 2
        assert [c["system"] for c in b[-4:]] == [digest(body["prompt_content"])] * 2 + [
            digest(web["retained"])
        ] * 2
    else:
        assert web["usage"]["locked"] == 0

    left, right = ([c for c in calls if c["role"] == "optimizer"] for calls in (a, b))
    assert len(left) >= len(right)
    turn = 0
    for reference, actual in zip(left, right):
        message = actual["user"]
        if actual["stage"] == "failure":
            turn += 1
        if actual["stage"] in ("failure", "success"):
            header, text = message.split("\n\n", 1)
            assert json.loads(header) == {
                "goal": body["optimization_goal"],
                "protected_fragments": [TITLE],
                "previous_rejection": web["steps"][turn - 1]["feedback"],
            }
            if turn == 1:
                assert text.count("Development pair ") == (3 if actual["stage"] == "failure" else 1)
            message = "\n".join(
                line for line in text.split("\n") if not line.startswith("Development pair ")
            )
        # After a veto the trainer sees a different parent, history and rollout.
        assert (reference["user"] != message) == (scenario == "veto" and turn == 2)
        assert reference == {**actual, "user": reference["user"]}


def compare_decisions(body, direct, web, scenario):
    initial = body["prompt_content"]
    first, site_first = direct["steps"][0], web["steps"][0]
    assert len(direct["steps"]) == body["max_rounds"]
    assert len(web["steps"]) == (1 if scenario in ("empty", "truncated") else body["max_rounds"])
    for a, b in zip(direct["steps"], web["steps"]):
        for key in ("edits", "edit_statuses", "learning_rate"):
            assert a[key] == b[key]
        if a["parent"] == b["parent"]:
            assert a["development"] == b["development"]
            assert a["validation"] == b["validation"]
            if scenario not in ("budget", "protected"):
                assert a["candidate"] == b["candidate"]
    assert (direct["retained"] != web["retained"]) == (scenario in ("veto", "truncated"))
    assert (direct["retained"] != web["delivered"]) == (scenario in ("veto", "truncated", "locked"))
    assert web["delivered"] == (web["retained"] if web["passed"] else initial)
    if scenario in ("inherit", "merge", "reject", "locked"):
        assert direct["retained"] == initial.replace(OLD, NEW)
    if scenario in ("reject", "veto"):
        assert web["steps"][1]["parent"] == initial
        (example,) = web["steps"][1]["feedback"]["counterexamples"]
        assert (example["case"], example["before"], example["after"]) == ("D1", "001", "1")
    if scenario == "veto":
        assert first["action"] == site_first["action"] == "accept_new_best"
        assert site_first["decision"] == "regression"
        assert site_first["validation"] == [1, 1, 0]
        assert site_first["candidate_development"] == [0, 1, 0, 1]
        assert direct["steps"][1]["parent"] == first["candidate"]
    elif scenario == "reject":
        assert first["action"] == site_first["action"] == "reject"
        assert direct["steps"][1]["parent"] == initial
    elif scenario == "inherit":
        assert direct["steps"][1]["parent"] == web["steps"][1]["parent"] == first["candidate"]
    elif scenario in ("empty", "truncated"):
        assert first["action"] == "skip_no_patches"
        assert site_first["decision"] == (
            "invalid_response" if scenario == "truncated" else "skip_no_patches"
        )
    elif scenario in ("budget", "protected"):
        assert first["validation"] is None and web["passed"] is None
        assert site_first["decision"] == (
            "budget_exhausted" if scenario == "budget" else "unsafe_edit"
        )
    elif scenario == "locked":
        assert web["passed"] is False


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_trainer_paths(scenario, archived_site, tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    check_skillopt()
    body = payload(
        "skill",
        rounds=1 if scenario in ("locked", "budget", "protected", "merge") else 2,
        protected_text=[TITLE],
        max_target_calls=7 if scenario == "budget" else 32,
        max_optimizer_calls=10,
    )
    body["optimizer_seed"] = 42
    # The archive stores the original transport payload. Supply the replay
    # selector only to today's site, never to the reference or archived task.
    replay = {**body, "optimizer": dict(body["optimizer"])}
    assert body["optimizer"].pop("skillopt_profile") == "legacy"
    web = Script(scenario)
    train_body = {
        **body,
        "test_cases": [q for q in body["test_cases"] if q["partition"] != "locked_test"],
    }
    subprocess.run(
        [sys.executable, "-m", "tests.integration.skillopt_reference", str(tmp_path)],
        input=json.dumps({"body": train_body, "scenario": scenario}),
        text=True,
        cwd=ROOT,
        env={"HOME": str(tmp_path), "PYTHONNOUSERSITE": "1", "PYTHONIOENCODING": "utf-8"},
        check=True,
        timeout=90,
    )
    upstream = load(tmp_path / "reference.json")
    result = website(replay, web, archived_site, monkeypatch)
    record = {"scenario": scenario, "task": body, "official": upstream, "site": result}
    (tmp_path / "comparison.json").write_text(json.dumps(record, ensure_ascii=False, indent=2))
    compare_requests(body, upstream, result, scenario)
    compare_decisions(body, upstream, result, scenario)
    # Keep the complete, human-readable evidence reproducible without updating it in CI.
    frozen = load(ARCHIVE)
    assert set(frozen["runs"]) == set(SCENARIOS)
    for path in (upstream, result):
        systems = path["usage"].pop("systems")
        assert systems == {key: frozen["systems"][key] for key in systems}
    assert record == frozen["runs"][scenario]


def test_site_inherits_official_winner_even_if_development_regresses(site, monkeypatch):
    body = payload("skill", rounds=2, protected_text=[TITLE])
    body["optimizer_seed"] = 42
    current = website(body, Script("veto"), site, monkeypatch)
    original = load(ARCHIVE)["runs"]["veto"]["official"]
    assert current["steps"][0]["decision"] == "accepted"
    assert current["steps"][0]["candidate_development"] == [0, 1, 0, 1]
    assert current["steps"][1]["feedback"] is None
    for actual, upstream in zip(current["steps"], original["steps"], strict=True):
        for key in ("parent", "candidate", "action", "retained", "validation", "edits"):
            assert actual[key] == upstream[key]
