"""No provider, Harbor installation or original temporary workspaces required."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.agent_delivery import Guidance, digest, inspect_actions, routing_label
from scripts import harness_delivery as d

h = d.h
FIX = d.OUT / "fixture"
LOG = d.OUT / "review"


def test_archived_and_scripted_results_reproduce(tmp_path):
    d.export(tmp_path / "report", FIX)
    for name in ("archive", "simulation"):
        assert (tmp_path / "report" / (name + ".json")).read_bytes() == (
            LOG / (name + ".json")
        ).read_bytes()
    former = h.load(LOG / "archive.json")["summary"]
    assert former["trials"] == 64 and former["readback"] == {"not_read": 64}
    assert former["reply"]["conflict"] == 5 and former["conflicting_fields"] == 9
    assert former["consistent_but_incorrect"] == 11
    assert former["false_trigger_timing"] == {"same_message": 8}
    assert (former["load_precision"], former["load_recall"], former["false_trigger_rate"]) == (
        2 / 3,
        1,
        0.5,
    )
    fixture = h.load(LOG / "simulation.json")["summary"]
    assert fixture["readback"] == {"verified": 16}
    assert fixture["changed_after_read"] == 8
    assert fixture["first_attempt"] == {"after_input": 4, "not_attempted": 4}


def test_handoff_has_no_label_or_business_reward_dependency():
    records = h.load(FIX / "agent.json")["records"]
    replies = h.load(FIX / "replies.json")
    initial = h.handoff(records, replies)
    for r in records:
        del r["reward"], r["positive"]
    assert initial == h.handoff(records, replies)
    assert all(v["readback"] == "verified" for v in initial.values())
    with pytest.raises(ValueError, match="duplicate delivery"):
        h.handoff([*records, records[0]], replies)
    info = next(iter(replies.values()))
    info["trace_sha"] = "other"
    with pytest.raises(ValueError, match="unmatched"):
        h.handoff(records, replies)


def test_guidance_is_opt_in_and_separable(tmp_path):
    suite = h.suite
    assert not Guidance().prompt()
    assert Guidance(route=True, readback=True).prompt() == "\n".join(
        [Guidance(route=True).prompt(), Guidance(readback=True).prompt()]
    )
    for flag in (False, True):
        work = tmp_path / str(flag)
        guide = Guidance(route=flag).prompt()
        name = suite.build(work, "rental", "B", guidance=guide)
        prompts = h.load(work / name / "evals/evals.json")["evals"]
        assert all(entry["prompt"].endswith(guide) for entry in prompts)
        assert (work / name / "SKILL.md").read_text() == suite.skill_document("rental", "B")


@pytest.mark.parametrize(
    ("file", "reply", "status"),
    [
        ('{"n":1}', '{"n":true}', "conflict"),
        ('{"n":1}', '{"n":1,"extra":2}', "conflict"),
        ('{"n":1}', '{"n":2} {"n":1}', "ambiguous"),
        ('{"n":1,"n":1}', "ok", "invalid_file"),
        ('{"n":1e999}', "ok", "invalid_file"),
        ('"浅湾"', "ok", "invalid_file"),
        ('{"n":1,"m":2}', '{"n":1}', "partial_match"),
        ('{"n":1}', "完成", "no_claim"),
        ('{"n":1}', "", "missing_reply"),
    ],
)
def test_final_claims(file, reply, status):
    events = [
        {"tool": "write", "file": "result.json", "success": True, "allowed": True, "content": file}
    ]
    info = {
        "actions": [["write", 1]],
        "trace_sha": "trial",
        "file_sha256": digest(file),
        "final_text": reply,
    }

    def verify():
        return h.delivery.check_delivery(events, "id", "trial", info, skill_available=False)

    assert verify()["delivery"]["status"] == status
    info["file_sha256"] = digest("changed")
    assert verify()["delivery"] == {"status": "digest_mismatch"}


def test_only_final_read_counts():
    write = {
        "tool": "write",
        "file": "result.json",
        "success": True,
        "allowed": True,
        "content": "{}",
    }
    read = {"tool": "read", "file": "result.json", "success": True, "allowed": True}

    def state(events, turns, hashes):
        return inspect_actions(
            events,
            [(e["tool"], i) for e, i in zip(events, turns, strict=True)],
            "id",
            skill_available=False,
            observed_reads=hashes,
        )[0]["readback"]

    assert state([write, read], [1, 1], {"1": digest("{}")}) == "stale_or_simultaneous"
    assert state([write, read, write], [1, 2, 3], {"1": digest("{}")}) == "stale_or_simultaneous"
    assert state([write, read], [1, 2], {}) == "unverified"
    assert state([write, read], [1, 2], {"1": digest("x")}) == "different"
    assert state([write, read], [1, 2], {"1": digest("{}")}) == "verified"


def test_trace_join_and_route_failures():
    records = h.load(d.run.OUT / "agent.json")["records"]
    turns = h.load(d.run.OUT / "tool_turns.json")
    replies = h.load(d.run.OUT / "replies.json")
    with pytest.raises(ValueError, match="incomplete"):
        d.attach_turns(records, replies, turns[:-1])
    other = deepcopy(turns)
    other[0]["arm"] = "D" if turns[0]["arm"] == "C" else "C"
    with pytest.raises(ValueError, match="another trial"):
        d.attach_turns(records, replies, other)
    read = {"tool": "read", "file": "input/id/request.json", "allowed": True, "success": True}
    skill = {"tool": "skill", "target": True, "allowed": True, "success": False}
    route = inspect_actions([read, skill], [("read", 1), ("skill", 2)], "id", skill_available=True)[
        0
    ]["route"]
    assert route["attempts"] == 1 and not route["loads"]
    assert routing_label(route, True) == "missed" and routing_label(None, True) is None
    with pytest.raises(ValueError, match="missing"):
        inspect_actions([read], [], "id", skill_available=True)


def test_readback_must_be_complete():
    def capture(text):
        event = {
            "type": "tool_use",
            "part": {
                "tool": "read",
                "messageID": "first",
                "state": {
                    "status": "completed",
                    "input": {"filePath": "result.json"},
                    "output": text,
                },
            },
        }
        return h.delivery.action_evidence(json.dumps(event))["read_digests"]

    lines = "<content>\n1: {}\n\n(End of file - total 1 lines)\n</content>"
    assert capture(lines) == {"0": digest("{}")}
    assert not capture(lines.replace("1:", "2:"))
    assert not capture(lines.replace("1 lines", "2 lines"))


def test_simulation_rejects_unstaged_guidance(tmp_path):
    n = next(iter(d.run.CASES))
    name = d.run.s.build(tmp_path / f"{n}-B", n, "B", cases=d.run.CASES, snapshot=True)
    assert name == d.run.CASES[n]["name"]
    with pytest.raises(ValueError, match="staged simulation"):
        d.save_simulation(tmp_path, tmp_path / "export")
    assert not (tmp_path / "export").exists()
