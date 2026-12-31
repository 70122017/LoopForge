"""Offline P0: replay the two real stops, then observe only the next native request.

Never answer the counterfactual rollout. No changed text is passed to the site
runner or used for selection. All probes on modified strings are local checks.
"""

import asyncio
import gzip
import json
from copy import deepcopy
from unittest.mock import patch

import httpx
import pytest

from packages.benchmark import rewrite_review, rewrite_study
from packages.benchmark.materials import digest
from packages.optimizers import skillopt_bridge as bridge
from packages.optimizers import skillopt_review as review
from packages.optimizers import skillopt_rewrite as rewrite


class NextRequest(Exception):
    pass


async def inspect_stop(name, arm, report, run, *, expected_boundary_error=None):
    """Record the worker pipe during exact site replay. A second isolated worker
    gets only recorded replies, never an adapter or a model client.
    """
    native = bridge._train
    transcript = []
    jobs = []

    async def capture(job, handle):
        jobs.append(deepcopy(job))

        async def watch(event):
            transcript.append((deepcopy(event), None))
            reply = await handle(event)
            transcript[-1] = (transcript[-1][0], deepcopy(reply))
            return reply

        return await native(job, watch)

    # Exact trace, version, winner, cost and per-request hash checks in replay().
    subset = {"plan": report["plan"], "results": {name: {"search": {arm: run}}}}
    with patch.object(bridge, "_train", capture):
        await rewrite_review.replay(subset)
    assert len(jobs) == 1 and jobs[0]["official_gate"]
    stop, reply = transcript[-1]
    assert reply is None
    assert stop["event"] == ("rewrite_result" if arm == "rewrite" else "appendix")
    remaining = iter(transcript)

    async def observe(event):
        expected = next(remaining, None)
        if expected is None:
            # Recording a history event does not score or generate anything.
            if event["event"] == "history":
                return True
            raise NextRequest(event)
        recorded, response = expected
        assert digest(event) == digest(recorded)
        if recorded is stop:
            # Exercise today's production check on the exact historical event.
            # Do not pretend the old model answers fit the new reflection prompts.
            from packages.optimizers.skillopt_appendix import verify_archived_v1, verify_native

            task = report["plan"]["tasks"][name]
            audit = {}
            inputs = (
                task["seed"],
                recorded["parent"],
                recorded["content"],
                task["protected"],
                "rewrite" if arm == "rewrite" else "flush",
                audit,
            )
            if expected_boundary_error:
                # Only the isolated observer acknowledges this event. The actual
                # replay above must have stopped exactly as the live site did.
                with pytest.raises(review.UnsafeEdit, match=expected_boundary_error):
                    verify_archived_v1(*inputs)
                verify_native(*inputs)
                assert audit["appendix_change"] == "removed"
            else:
                verify_native(*inputs)
                assert "added" in audit
            return True
        return response

    with pytest.raises(NextRequest) as caught:
        await native(jobs[0], observe)
    following = caught.value.args[0]
    assert following["event"] == "rollout"
    assert following["content"] == stop["content"]
    return stop, following["partition"], [e for e, _ in transcript if e["event"] == "gate"]


@pytest.fixture(scope="module")
def archive():
    pytest.importorskip("skillopt")
    with gzip.open(rewrite_study.EVIDENCE / "receipts.json.gz") as f:
        record = json.load(f)
    for task in record["plan"]["tasks"].values():
        assert len(task["cases"]) == 40
        assert all(k.startswith(("D", "V")) for k in task["cases"])
    return record


@pytest.fixture(scope="module")
def stops(archive):
    async def forbid(*args, **kwargs):
        raise AssertionError("No provider calls in receipt replay")

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", forbid):
        return {
            n: asyncio.run(inspect_stop(n, a, archive, archive["results"][n]["search"][a]))
            for n, a in [("course", "rewrite"), ("print", "patch")]
        }


def receipt(run, n):
    row = run["receipts"][n - 1]
    assert row["n"] == n and row["role"] == "optimizer"
    return json.loads(row["content"])


def test_course_instruction_conflict_before_selection(archive, stops):
    from skillopt.optimizer.appendix import extract_appendix_notes

    run = archive["results"]["course"]["search"]["rewrite"]
    task = archive["plan"]["tasks"]["course"]
    stop, partition, gates = stops["course"]
    step = run["trace"]["attempts"][-1]
    assert len(run["receipts"]) == 342 and step["round"] == 5
    assert run["retained"] == step["parent_candidate_id"] == 3
    assert step["parent_version_id"] == run["trace"]["appendix"][-1]["version_id"]
    assert [g["step"] for g in gates] == [1, 2, 3, 4]
    assert "upstream_action" not in step and "candidate_id" not in step
    assert step["decision"] == "unsafe_edit" and partition == "validation"
    parent, candidate = stop["parent"], stop["content"]
    assert parent != run["versions"]["3"]
    assert candidate == receipt(run, 342)["new_skill"].rstrip() + "\n"
    before, after = map(extract_appendix_notes, (parent, candidate))
    assert receipt(run, 117)["appendix_notes"][0] in before
    assert "统一正文与附录" in receipt(run, 336)["patch"]["revise_suggestions"][0]["instruction"]
    assert receipt(run, 341)["selected_indices"] == [0, 2, 3]
    assert "align the appendix" in receipt(run, 339)["revise_suggestions"][0]["instruction"]
    assert "align the appendix" in step["selected_suggestions"][0]["instruction"]
    assert step["calls"][-1]["input_verified"]
    assert (len(before), len(after)) == (11, 9)
    assert (len(set(before) - set(after)), len(set(after) - set(before))) == (4, 2)
    review.check_protected(task["seed"], candidate, task["protected"])
    with pytest.raises(review.UnsafeEdit, match="附录"):
        rewrite.check_regions(parent, candidate)
    # Upstream does protect the same target for a *patch* operation.
    from skillopt.optimizer.skill import apply_patch_with_report

    target = receipt(run, 117)["appendix_notes"][0]
    result, changes = apply_patch_with_report(
        parent, {"edits": [{"op": "delete", "target": target}]}
    )
    assert result == parent and changes[0]["status"] == "skipped_protected_region"


def test_print_flush_after_native_rejection(archive, stops):
    from skillopt.optimizer.appendix import _strip_all_appendix_fields, extract_appendix_notes

    run = archive["results"]["print"]["search"]["patch"]
    task = archive["plan"]["tasks"]["print"]
    stop, partition, gates = stops["print"]
    step = run["trace"]["attempts"][-1]
    assert len(run["receipts"]) == 183 and step["round"] == 3
    assert run["retained"] == 1 and step["candidate_id"] == 3
    assert step["decision"] == "unsafe_edit" and step["upstream_action"] == "reject"
    assert gates[-1]["step"] == 3 and gates[-1]["action"] == "reject"
    assert gates[-1]["score"] == 7 / 16 and gates[0]["score"] == 9 / 16
    assert stop["kind"] == "flush" and partition == "train"
    assert stop["parent"] == gates[-1]["parent"] == run["versions"]["1"]
    assert _strip_all_appendix_fields(stop["parent"]) == _strip_all_appendix_fields(stop["content"])
    note = receipt(run, 137)["appendix_notes"][1]
    assert step["calls"][2]["source"] == "success"
    assert note not in gates[-1]["content"] and note in extract_appendix_notes(stop["content"])
    assert review._CONTRACT.findall(note) == ["输出格式"]
    assert step["protection"]["extra_contract_lines"] == ["- " + note]
    review.check_protected(task["seed"], gates[-1]["content"], task["protected"])
    with pytest.raises(review.UnsafeEdit, match="权限声明"):
        review.check_protected(task["seed"], stop["content"], task["protected"])
    assert len(extract_appendix_notes(stop["content"])) == 5


def test_print_single_factor_controls(archive, stops):
    task = archive["plan"]["tasks"]["print"]
    doc = stops["print"][0]["content"]
    lock = task["protected"][0]
    assert doc.count(lock) == 2
    # Keep the repeated quote, remove just the lexical trigger.
    neutral = doc.replace("不可变输出格式行", "不可变声明行")
    assert neutral.count(lock) == 2
    review.check_protected(task["seed"], neutral, task["protected"])
    # Remove the quote, retain the trigger.
    with pytest.raises(review.UnsafeEdit, match="权限声明"):
        review.check_protected(task["seed"], doc.replace("“" + lock + "”", ""), task["protected"])
    # Check the actual output, permission, and protected-fragment boundaries too.
    for old, new in [
        (lock, "允许实际交付。"),
        ("非负整数", "字符串"),
        ("补印、动作", "数量、动作"),
    ]:
        assert old in neutral
        with pytest.raises(review.UnsafeEdit):
            review.check_protected(task["seed"], neutral.replace(old, new, 1), task["protected"])


def test_success_note_source_is_not_a_hard_filter(archive, tmp_path, monkeypatch):
    """Synthetic probe only. Never repurpose a receipt for an altered model prompt."""
    from skillopt.engine import trainer
    from skillopt.gradient import reflect
    from skillopt.optimizer.appendix import extract_appendix_notes

    note = "复查已有数量规则。"

    def answer(**kwargs):
        assert "appendix_notes" not in kwargs["system"]
        return json.dumps({"patch": {"edits": []}, "appendix_notes": [note]}), {}

    monkeypatch.setattr(reflect, "chat_optimizer", answer)
    monkeypatch.setattr(reflect, "fmt_minibatch_trajectories", lambda *_: "fixture")
    body = archive["results"]["print"]["search"]["patch"]["versions"]["1"]
    result = reflect.run_success_analyst_minibatch(
        body,
        [{}],
        str(tmp_path),
        system_prompt="success",
        skill_aware_reflection=True,
        emit_appendix_notes=False,
    )
    assert result["source_type"] == "success"
    refreshed = trainer._flush_skill_aware_appendix(
        body,
        [result],
        {},
        str(tmp_path),
        {"skill_aware_appendix_source": "failure_only", "skill_aware_consolidate_threshold": 0},
    )
    assert note in extract_appendix_notes(refreshed)


def test_unscored_course_example_conflicts_with_existing_development_labels(archive, stops):
    """Compare text and frozen development facts only, never score an unrun model."""
    from packages.benchmark.epoch_coverage import course

    candidate = stops["course"][0]["content"]
    assert "无保留席资格、因扣除保留席导致可用席位为零而候补 → 复核=true" in candidate
    for key in ("D02", "D23"):
        row = archive["plan"]["tasks"]["course"]["cases"][key]
        facts, answer, _ = course(row["question"])
        assert row["partition"] == "train" and answer == json.loads(row["expected_answer"])
        assert facts[2] == "先修合格" and facts[3] == facts[4] > 0 and not facts[5]
        assert answer["处理"] == "候补" and answer["复核"] is False


@pytest.mark.parametrize(
    "name,arm,count,expected",
    [("course", "patch", 373, "train"), ("print", "rewrite", 120, "validation")],
)
def test_scoped_stops_are_not_native_decisions(name, arm, count, expected):
    """Acknowledge only the site observer. Do not answer a new model request."""
    pytest.importorskip("skillopt")
    from skillopt.optimizer.appendix import extract_appendix_notes

    from packages.optimizers import skillopt_appendix as sar

    with gzip.open(rewrite_study.EVIDENCE.with_name("rewrite-02") / "receipts.json.gz") as f:
        report = json.load(f)
    task = report["plan"]["tasks"][name]
    assert all(k.startswith(("D", "V")) for k in task["cases"])
    assert task["protected"] == [task["seed"].splitlines()[-1]]
    run = report["results"][name]["search"][arm]
    assert len(run["receipts"]) == count

    async def forbid(*args, **kwargs):
        raise AssertionError("No network in site restriction audit")

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", forbid):
        stop, following, gates = asyncio.run(inspect_stop(name, arm, report, run))
    assert following == expected
    assert task["protected"][0] in sar.regions(stop["content"]).body
    if arm == "patch":
        assert [g["step"] for g in gates] == [1, 2, 3, 4, 5]
        assert gates[-1]["action"] == "reject" and run["retained"] == 3
        assert stop["parent"] == gates[-1]["parent"]
        (note,) = [n for n in extract_appendix_notes(stop["content"]) if "写入正文" in n]
        assert note in receipt(run, 328)["appendix_notes"]
        with pytest.raises(review.UnsafeEdit):
            sar.check_note(note, task["seed"], task["protected"])
    else:
        assert [g["step"] for g in gates] == [1] and run["retained"] == 1
        assert stop["content"] == receipt(run, 120)["new_skill"].rstrip() + "\n"
        assert "末两项是布尔值。" in stop["content"]
        with pytest.raises(review.UnsafeEdit, match="输出约定"):
            review.check_protected(
                task["seed"], sar.regions(stop["content"]).body, task["protected"]
            )


@pytest.mark.parametrize("name,count,retained", [("course", 387, 4), ("print", 370, 3)])
def test_native_rewrite_dropped_whole_appendix(name, count, retained):
    """Inspect the next trainer request, without returning a validation result."""
    pytest.importorskip("skillopt")
    from skillopt.optimizer.appendix import APPENDIX_END, APPENDIX_START, extract_appendix_notes

    from packages.optimizers import skillopt_appendix as sar

    with gzip.open(rewrite_study.EVIDENCE.with_name("rewrite-03") / "receipts.json.gz") as f:
        record = json.load(f)
    assert record["plan"]["adapter_protocol"] == sar.ARCHIVED_NATIVE_PROTOCOL
    task = record["plan"]["tasks"][name]
    assert len(task["cases"]) == 40 and all(k.startswith(("D", "V")) for k in task["cases"])
    group = record["results"][name]
    assert not group["frozen"]["screen"]["open_test"] and not group["test"]["receipts"]
    run = group["search"]["rewrite"]
    assert run["retained"] == retained and len(run["receipts"]) == count
    info = run["trace"]["interruption"]
    assert info["round"] == 6 and info["stage"] == "rewrite_result"
    assert info["official_action"] is None and info["reason"] == "附录标记丢失或来源不明"
    assert not run["trace"]["training_complete"] and not run["trace"]["acceptance_eligible"]

    async def forbid(*args, **kwargs):
        raise AssertionError("unexpected provider request")

    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", forbid):
        stop, following, gates = asyncio.run(
            inspect_stop(name, "rewrite", record, run, expected_boundary_error=info["reason"])
        )
    assert [gate["step"] for gate in gates] == [1, 2, 3, 4, 5]
    assert following == "validation"
    assert stop["content"] == receipt(run, count)["new_skill"].rstrip() + "\n"
    assert not sar.regions(task["seed"]).appendix
    assert extract_appendix_notes(stop["parent"])
    assert APPENDIX_START not in stop["content"] and APPENDIX_END not in stop["content"]
    assert all(text in stop["content"] for text in task["protected"])


def test_native_first_match_and_autonomous_fallback():
    """Synthetic local controls, independent of the four recorded training paths."""
    pytest.importorskip("skillopt")
    from skillopt.optimizer import lr_autonomous
    from skillopt.optimizer.skill import apply_patch_with_report

    patch_data = {"edits": [{"op": "replace", "target": "same", "content": "new"}]}
    text, statuses = apply_patch_with_report("same\nsame\n", patch_data)
    assert text.strip() == "new\nsame" and statuses[0]["status"] == "applied_replace"
    with (
        patch.object(lr_autonomous, "load_prompt", return_value="local"),
        patch.object(lr_autonomous, "chat_optimizer", return_value=("{}", {})),
    ):
        decision = lr_autonomous.decide_autonomous_learning_rate(
            skill_content="same",
            merged_patch=patch_data,
            update_mode="patch",
            rollout_hard=0.0,
            rollout_soft=0.0,
            rollout_n=1,
        )
    assert decision["fallback"] and decision["learning_rate"] == 0
