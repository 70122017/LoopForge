"""Full subscription entry with synthetic answers only. No credentials or live CLI."""

import asyncio
import json
import socket
from collections import Counter

import pytest

from packages.evaluation.skill_bundle import encode
from scripts import codex_iteration as entry
from scripts import codex_probe, iteration_offline
from tests.integration.test_codex_business import LINES, USAGE, answer, procurement, propose


def arm(name, engine="skillopt", feedback=True, target="skill"):
    return {"id": name, "target": target, "engine": engine, "progress_feedback": feedback}


A = arm("direct", "direct")
B = arm("skillopt_off", feedback=False)
C = arm("skillopt_on")


@pytest.fixture(autouse=True)
def no_provider(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected provider")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(codex_probe, "answer", deny)


def packet(tmp_path, arms, **overrides):
    root = tmp_path / "pack"
    _, cfg = procurement(root)
    cfg.update(arms=arms, **overrides)
    (root / "iteration.json").write_text(encode(cfg))
    return root


def result(t, p):
    return answer(p) if t["case"] else propose(t["round"], t["stage"], p)


def run(root, invoke, *, resume=False):
    plan = asyncio.run(entry.run(root, invoke=invoke))
    out = root.parent / "run"
    report = asyncio.run(entry.run(root, out, plan["seal"], invoke=invoke, resume=resume))
    assert report["external_calls"] == 0
    index = iteration_offline.summary(out)
    assert set(index["targets"]) == {"skill"}
    assert index["targets"]["skill"]["comparisons"] == report["targets"]["skill"]["comparisons"]
    frozen = json.loads((out / "training.json").read_text())["skill"]
    assert index["targets"]["skill"]["arms"].keys() == frozen.keys()
    return frozen, report


@pytest.mark.parametrize(
    "arms", [[A], [B], [C], [B, C], [A, B, C], [C, B, A], [arm("comparisons", "direct")]]
)
def test_arms_no_implicit_prompt_and_no_overwrite(tmp_path, arms):
    root = packet(tmp_path, arms)
    seen = []

    def send(t, p):
        assert t["target"] == "skill"
        if t["stage"] != "locked_test":
            assert t["arm"] in {a["id"] for a in arms}
        assert "validation-local" not in p and "locked_test-local" not in p
        seen.append((t, p))
        return str(t["n"]), USAGE, result(t, p)

    training, report = run(root, send)
    assert [r["arm"] for r in training.values()] == arms
    assert report["sessions"]["attempts"] == len(seen)
    assert report["acceptance_calls"] == report["targets"]["skill"]["unique_bodies"] * 6
    assert all(len(r["steps"]) == 4 for r in training.values())
    assert all(r["engine"] == r["arm"]["engine"] for r in training.values())
    assert all(
        r["meter"]["attempts"] + r["meter"]["shared_reuses"] == sum(r["calls"].values())
        for r in training.values()
    )
    evaluated = report["targets"]["skill"]
    if not any(a["engine"] == "direct" for a in arms):
        assert evaluated["vs_direct"] is None
    if not (B in arms and C in arms):
        return
    off, on = training[B["id"]], training[C["id"]]
    assert off["steps"][1]["development_progress"] == on["steps"][1]["development_progress"]
    assert off["steps"][1]["development_progress"]["by_case"]["da"]["fixed"]
    assert not off["meter"]["feedback_observed"] and on["meter"]["feedback_observed"]
    assert off["steps"][0] == on["steps"][0]
    assert off["steps"][1]["parent_sha"] == on["steps"][1]["parent_sha"]
    assert off["steps"][1]["feedback_sha"] != on["steps"][1]["feedback_sha"]
    assert all(
        "development_progress " + '{"' not in str(e["messages"])
        and '"development_progress": {' not in str(e["messages"])
        for e in off["edits"]
    )
    source, receiver = [t["id"] for t in arms if t["engine"] == "skillopt"]
    prefix = training[receiver]["meter"]["prefix"]
    assert prefix["observed"] and prefix["source"] == source and prefix["fork"]["round"] == 2
    first = next(t for t, p in seen if t.get("arm") == receiver)
    assert first["stage"] == "analyst" and first["round"] == 2
    assert first["request_sha"] == prefix["fork"]["request_sha"]
    shared = json.loads((tmp_path / "run" / "shared.json").read_text())
    reused = [r for r in shared if r["arm"] == receiver]
    assert len(reused) == prefix["shared_calls"] == 27
    assert sum(r["stage"] == "analyst" for r in reused) == 2
    assert sum(r["stage"] == "merge" for r in reused) == 1
    assert len([t for t, p in seen if t["stage"] == "validation" and t["batch"] == 0]) == 6
    assert all(r["source"] < first["n"] for r in reused)
    assert Counter(t["arm"] for t, p in seen if t["stage"] == "slow_update") == {
        source: 3,
        receiver: 3,
    }
    assert evaluated["comparisons"]["feedback_intervention"] is True


def test_identical_requests_all_the_way_no_intervention(tmp_path):
    root = packet(tmp_path, [B, C])

    def send(t, p):
        assert t.get("arm") != C["id"]
        # All ordinary development observations are correct across distinct
        # parent texts. No repeated observation and no changed field to send.
        if t["stage"] == "development":
            old = next(line for line in LINES if line in p.splitlines())
            payload = answer(p.replace(old, LINES[-1]))
        else:
            payload = result(t, p)
        return str(t["n"]), USAGE, payload

    training, report = run(root, send)
    right = training[C["id"]]["meter"]
    assert right["attempts"] == 0 and not right["prefix"]["observed"]
    assert right["prefix"]["fork"] is None
    assert right["shared_reuses"] == sum(training[B["id"]]["calls"].values())
    assert report["targets"]["skill"]["comparisons"]["feedback_intervention"] is False


@pytest.mark.parametrize(
    "arms",
    [
        [],
        [B, B],
        [arm("x", "gepa")],
        [arm("acceptance")],
        [dict(A, progress_feedback=1)],
        [dict(B, extra=1)],
    ],
)
def test_invalid_arms_rejected(tmp_path, arms):
    root = packet(tmp_path, arms)
    with pytest.raises(ValueError):
        asyncio.run(entry.run(root, invoke=lambda *_: pytest.fail("unexpected dispatch")))


def test_failure_after_fork_replays_each_slot_once_and_preserves_independence(tmp_path):
    root = packet(tmp_path, [A, B, C])
    calls = []

    def fail_once(t, p):
        calls.append(t)
        if (
            t.get("arm") == C["id"]
            and t["stage"] == "merge"
            and t["round"] == 2
            and sum(r.get("arm") == C["id"] and r["stage"] == "merge" for r in calls) == 1
        ):
            raise TimeoutError()
        return str(t["n"]), USAGE, result(t, p)

    with pytest.raises(RuntimeError, match="TimeoutError"):
        run(root, fail_once)
    original = calls[-1]
    training, report = run(root, fail_once, resume=True)
    retry = calls[original["n"]]
    assert {**original, "n": retry["n"]} == retry
    assert report["sessions"]["attempts"] == len(calls)
    assert report["sessions"]["without_receipt"] == 1
    assert training[C["id"]]["meter"]["attempts"] == training[C["id"]]["meter"]["completed"] + 1
    assert report["sessions"]["prefix_replays"] == original["n"] - 1
    # Even identical later requests must be billed separately after a real fork.
    by_group = {
        a["id"]: [t for t in calls if t.get("arm") == a["id"] and t["stage"] == "slow_update"]
        for a in [B, C]
    }
    for before, after in zip(*by_group.values(), strict=True):
        assert before["n"] != after["n"] and before["request_sha"] == after["request_sha"]
    assert len(by_group[B["id"]]) == 3


def test_off_does_not_see_changes_and_only_first_changed_message_forks(tmp_path):
    root = packet(tmp_path, [B, C])

    def later(t, p):
        if t["stage"] == "development" and not any(line in p.splitlines() for line in LINES[2:]):
            # All correct on both seed and first admission. First real change in round 3.
            old = next(line for line in LINES if line in p.splitlines())
            return str(t["n"]), USAGE, answer(p.replace(old, LINES[4]))
        return str(t["n"]), USAGE, result(t, p)

    frozen, _ = run(root, later)
    off, on = frozen[B["id"]], frozen[C["id"]]
    assert off["steps"][:2] == on["steps"][:2]
    assert on["meter"]["prefix"]["fork"]["round"] == 3
    assert on["meter"]["prefix"]["shared_calls"] > 27
    assert not on["steps"][1]["development_progress"]["by_case"]
    assert "critical_losses" in str(on["steps"][2]["development_progress"])
    assert (
        off["native"]["trace"]["epochs"][0]["batches"]
        == on["native"]["trace"]["epochs"][0]["batches"]
    )


def test_changed_parent_or_instruction_is_not_a_feedback_fork(tmp_path, monkeypatch):
    from scripts.codex_transport import Subscription

    root = packet(tmp_path, [B, C])
    original = Subscription.edit

    def tamper(self, step, stage, messages, parent):
        if self.arm_id == C["id"] and step == 2 and stage == "analyst":
            messages = [messages[0] + " changed objective", messages[1]]
        return original(self, step, stage, messages, parent)

    monkeypatch.setattr(Subscription, "edit", tamper)

    def send(t, p):
        assert t.get("arm") != C["id"]
        return str(t["n"]), USAGE, result(t, p)

    with pytest.raises(ValueError, match="unexpected difference"):
        run(root, send)
    assert not (tmp_path / "run" / "opened.json").exists()


def test_selected_bodies_and_results_can_diverge_after_feedback(tmp_path):
    root = packet(tmp_path, [A, B, C])

    def send(t, p):
        if t.get("arm") == C["id"] and t["stage"] == "analyst":
            return str(t["n"]), USAGE, encode({"patch": {"edits": [], "reasoning": "保持原规则"}})
        return str(t["n"]), USAGE, result(t, p)

    frozen, report = run(root, send)
    assert frozen["direct"]["meter"]["feedback_observed"]
    assert frozen[B["id"]]["steps"][0] == frozen[C["id"]]["steps"][0]
    comp = report["targets"]["skill"]["comparisons"]
    assert comp["on_vs_off"]["net"] == -3
    assert not comp["on_vs_off"]["unchanged_body"]
    assert comp["on_vs_direct"]["net"] == -3


@pytest.mark.parametrize("changed_first", [True, False])
def test_mixed_analyst_prefix_survives_opposite_order_on_resume(tmp_path, changed_first):
    from scripts.codex_transport import Sessions

    sent = []
    messages = ["system", "one"]
    modified = ["system", "one + development progress"]
    same = ["system", "two"]

    def reply(t, p):
        sent.append(t)
        return str(t["n"]), USAGE, str(t["n"])

    def batch(resume, reverse):
        s = Sessions(tmp_path, limit=10, reserve=0, arms=[B, C], invoke=reply, resume=resume)
        args = ("skill", "skillopt", "analyst")

        def call(name, logical, base=None):
            return s.request(*args, logical, logical, step=2, arm_id=name, without_progress=base)

        assert call(B["id"], messages) == "1"
        assert call(B["id"], same) == "2"
        vals = {}
        for kind in ("same", "changed") if reverse else ("changed", "same"):
            vals[kind] = (
                call(C["id"], same) if kind == "same" else call(C["id"], modified, messages)
            )
        assert not s.pending
        return vals, s.meter("skill", C["id"])

    expected = batch(False, not changed_first)
    assert expected[0]["same"] == ("4" if changed_first else "2")
    assert batch(True, changed_first) == expected
    assert len(sent) == (4 if changed_first else 3)


def test_first_seen_question_with_a_nonoriginal_draft_is_not_a_seed(tmp_path):
    from scripts.codex_transport import Sessions

    def reply(t, p):
        return str(t["n"]), USAGE, str(t["n"])

    s = Sessions(tmp_path, limit=10, reserve=0, arms=[A, B], invoke=reply, seed_sha="original")
    for n, a in enumerate((A, B), 1):
        m = s.model("skill", a["engine"], arm=a)
        assert m.answer_at(
            {"messages": ["Q"]},
            partition="development",
            case="new",
            repeat=1,
            body_sha="later",
            batch=6,
            fresh=False,
        ) == str(n)


def test_identical_analysts_do_not_collapse_or_swap_if_the_second_finishes_first(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from scripts.codex_transport import Sessions

    first, release = Event(), Event()

    def reply(t, p):
        if t["n"] == 1:
            first.set()
            assert release.wait(5)
        return str(t["n"]), USAGE, f"answer-{t['n']}"

    def pair(resume=False):
        s = Sessions(tmp_path, limit=2, reserve=0, arms=[B, C], invoke=reply, resume=resume)
        return s.model("skill", "skillopt", arm=B), s.model("skill", "skillopt", arm=C)

    b, c = pair()
    args = (1, "analyst", ["system", "same"], "parent")
    with ThreadPoolExecutor(1) as pool:
        one = pool.submit(b.edit, *args)
        try:
            assert first.wait(5)
            assert b.edit(*args) == "answer-2"
        finally:
            release.set()
        assert one.result() == "answer-1"
    assert [c.edit(*args) for _ in range(2)] == ["answer-1", "answer-2"]
    for model in pair(resume=True):
        assert [model.edit(*args) for _ in range(2)] == ["answer-1", "answer-2"]


def test_confirmation_binds_feedback_even_when_group_names_do_not_change(tmp_path):
    root = packet(tmp_path, [A, B, C])

    def forbid(*_):
        pytest.fail("unexpected dispatch")

    plan = asyncio.run(entry.run(root, invoke=forbid))
    path = root / "iteration.json"
    cfg = json.loads(path.read_text())
    cfg["arms"][1]["progress_feedback"] = True
    path.write_text(encode(cfg))
    with pytest.raises(ValueError, match="confirmation"):
        asyncio.run(entry.run(root, tmp_path / "run", plan["seal"], invoke=forbid))
    assert not (tmp_path / "run").exists()
