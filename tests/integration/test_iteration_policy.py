"""Compare the frozen grader, development feedback and real editor messages offline."""

import asyncio
import json
import shutil
from dataclasses import replace
from types import SimpleNamespace

import pytest

from apps.api.app.iteration_offline import Lane
from packages.evaluation.evidence import Binding
from packages.evaluation.skill_bundle import Bundle, encode, parse
from scripts import codex_iteration
from scripts.codex_transport import Subscription
from scripts.iteration_offline import EXAMPLE, load, simulate
from tests.integration import test_evaluation_iteration as harness
from tests.integration.test_evaluation_auto import fake as fake  # noqa: PLC0414
from tests.integration.test_evaluation_auto import site as site  # noqa: PLC0414
from tests.integration.test_iteration_validation_receipts import Model, compare
from tests.integration.test_skillopt_epoch_references import _development_pairs

CONDITION = {
    "name": "误通知",
    "priority": "critical",
    "kind": "error",
    "field": "通知",
    "where": "办理方式",
    "equals": '"释放"',
}


def packet(tmp_path, *, tolerance=None, relative=0.0):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    config = root / "config.yaml"
    spec = parse((root / "simulation.json").read_text())
    grader = "strict_json" if tolerance is None else "numeric"
    config.write_text(config.read_text().replace("grader: json", f"grader: {grader}"))
    if tolerance is None:
        spec["risk_rules"] = [CONDITION]
    else:
        config.write_text(config.read_text() + f"\nabs_tol: {tolerance}\nrel_tol: {relative}\n")
        spec["critical"] = []
        spec["answers"] = dict.fromkeys(spec["answers"], 105)
        rows = root / "dataset.jsonl"
        rows.write_text(
            "\n".join(
                encode(dict(parse(line), expected=100)) for line in rows.read_text().splitlines()
            )
        )
    (root / "simulation.json").write_text(encode(spec))
    return root, spec


@pytest.mark.parametrize("engine", ["gepa", "skillopt"])
def test_frozen_rule_reaches_actual_editor(site, fake, monkeypatch, tmp_path, engine):
    root, spec = packet(tmp_path)
    monkeypatch.setattr(harness, "load", lambda _: (Bundle(root), spec))
    run, _, _, _ = compare(site, monkeypatch, engine, Model)
    first = encode([e["messages"] for e in run["edits"] if e["round"] == 1])
    assert "误通知" in first and "business_risks" in first
    if engine == "skillopt":
        # Reconstruct the comparison arm from the pinned worker's actual prompts.
        sub = Subscription(None, "skill", engine, {"id": "on", "progress_feedback": True})
        observed = set()
        labels = ("\ndevelopment_progress ", '"development_progress": ')
        for e in run["edits"]:
            if e["stage"] != "analyst" or not any(x in e["messages"][1] for x in labels):
                continue
            step = e["round"]
            sub.record_feedback(step, run["steps"][step - 1]["development_progress"], [])
            stripped = sub._baseline(e["messages"])
            assert stripped and "business_risks" in stripped[1]
            assert not any(x in stripped[1] for x in labels)
            observed.add("failure" if "Failure reason:" in stripped[1] else "success")
        assert observed == {"success", "failure"}


@pytest.mark.parametrize("engine", ["gepa", "skillopt"])
@pytest.mark.parametrize("tolerance", [0, 4])
def test_numeric_policy_reaches_actual_editor(site, fake, monkeypatch, tmp_path, engine, tolerance):
    root, spec = packet(tmp_path, tolerance=tolerance)
    monkeypatch.setattr(harness, "load", lambda _: (Bundle(root), spec))
    run, _, _, _ = compare(site, monkeypatch, engine, Model)
    messages = run["edits"][0]["messages"]
    user = messages if isinstance(messages, str) else messages[-1]
    policy = encode({"abs_tol": float(tolerance), "rel_tol": 0.0})
    assert policy in user and "business_risks" not in user
    assert "out_of_tolerance" in user
    if engine == "skillopt":
        cross = [m["messages"][-1] for m in run["native"]["cross"] if "messages" in m]
        assert cross and all(policy in message for message in cross)
    assert Bundle(root).grader.grade("103", "100")[0] == int(tolerance == 4)


@pytest.mark.parametrize("tolerance", [None, 0, 4])
def test_policy_in_preview_and_direct_editor(tmp_path, tolerance):
    root, spec = packet(tmp_path, tolerance=tolerance, relative=0.01)
    spec["arms"] = [
        {"id": "direct", "engine": "direct", "target": "prompt", "progress_feedback": True}
    ]
    (root / "simulation.json").write_text(encode(spec))
    plan = asyncio.run(simulate(root))
    out = tmp_path / "offline"
    asyncio.run(simulate(root, out, plan["seal"]))
    run = parse((out / "training.json").read_text())["prompt"]["direct"]
    first = json.loads(run["edits"][0]["messages"][-1])
    if tolerance is None:
        assert plan["risk_rules"] == [CONDITION]
        assert "误通知" in first["goal"]
        facts = {r["id"]: r["business_risks"] for r in first["development"]}
        assert facts["q02"][0]["hit"] and all(not facts[i] for i in ("q01", "q03"))
    else:
        assert plan["numeric_tolerance"] == {"abs_tol": float(tolerance), "rel_tol": 0.01}
        assert encode(plan["numeric_tolerance"]) in first["goal"]
    assert all("business_risks" not in str(t) for b in run["batches"] for t in b["trials"])


def test_conditions_are_validated_only_on_development(tmp_path):
    root, spec = packet(tmp_path)
    path = root / "dataset.jsonl"
    lines = list(map(parse, path.read_text().splitlines()))
    lines[-1]["expected"]["办理方式"] = "仅验收"
    path.write_text("\n".join(map(encode, lines)))
    spec["risk_rules"] = [dict(CONDITION, equals='"仅验收"')]
    (root / "simulation.json").write_text(encode(spec))
    with pytest.raises(ValueError, match="risk_scope"):
        load(root)


def test_research_plan_uses_the_same_rule_validation_before_any_calls(tmp_path):
    root, spec = packet(tmp_path)
    config = root / "config.yaml"
    config.write_text(config.read_text().replace("offline-script", "codex-subscription"))
    plan = root / "iteration.json"
    for key in ("selector", "edits", "outputs", "answers", "skillopt_profile"):
        spec.pop(key, None)
    spec.update(rounds=4, session_limit=spec["acceptance_limit"] + 50)
    plan.write_text(encode(spec))
    assert codex_iteration.load(root)[1]["risk_rules"] == [CONDITION]
    for rule, error in [
        (dict(CONDITION, field="不存在的字段"), "risk_scope"),
        (dict(CONDITION, field="办理方式", kind="high"), "risk_number"),
    ]:
        plan.write_text(encode(dict(spec, risk_rules=[rule])))
        with pytest.raises(ValueError, match=error):
            codex_iteration.load(root)


def test_historical_risk_projection_preserves_development_grades(tmp_path):
    # Regrade recorded developer answers only. Repeated observations are not new cases.
    root, spec = packet(tmp_path)
    spec["critical"] = []
    spec["risk_rules"] = [
        dict(CONDITION, name="多补印", field="补印", where="动作", equals='"交付"', kind="high")
    ]
    seen, risks = 0, []
    for _, window in _development_pairs():
        for batch in window.values():
            if "补印" not in parse(batch[0]["reference_text"]):
                continue
            by_id = {f"d{row['id']}": row for row in batch}
            dataset = [
                {
                    "id": uid,
                    "family": uid,
                    "prompt": row["conversation"][0]["content"],
                    "input": {},
                    "expected": parse(row["reference_text"]),
                    "should_trigger": True,
                }
                for uid, row in by_id.items()
            ]
            (root / "dataset.jsonl").write_text("\n".join(map(encode, dataset)))
            bundle = Bundle(root)
            bindings = tuple(
                Binding(replace(case, partition="development"), i)
                for i, case in enumerate(bundle.plan("imported").cases, 1)
            )
            replay = SimpleNamespace(
                answer_at=lambda _, case, rows=by_id, **kw: rows[case]["conversation"][-1][
                    "content"
                ]
            )
            lane = Lane(bundle, bindings, "prompt", "gepa", spec, replay)
            for uid, fact in lane.feedback(1, lane.versions[0]).items():
                assert fact["passed"] == by_id[uid]["hard"]
                risks.extend(fact["business_risks"])
                seen += 1
    assert (seen, len(risks), sum(r["hit"] for r in risks)) == (160, 32, 7)
