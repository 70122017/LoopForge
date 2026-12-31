"""Offline contract tests. These tests do not need Docker, Skill-up, or an SDK."""

import base64
import hashlib
import json

import pytest

from scripts import probe_local_langfuse as lf
from scripts import probe_skill_up as probe


def test_equal_totals_hide_a_regression():
    results = {
        arm: {cid: probe.judge(cid, probe.scripted_reply(cid, arm)) for cid in probe.CASES}
        for arm in probe.ARMS
    }
    assert results["C"] == results["D"]
    assert results["D"]["dev02"]["invented_amounts"] == 1
    assert results["E"]["dev02"]["passed"]
    assert not results["E"]["dev03"]["fields"]["initial_price"]
    assert all(sum(r["passed"] for r in rows.values()) == 2 for rows in results.values())
    assert probe.judge("dev01", "not JSON")["reason"] == "format_error"


def test_evaluation_inputs_and_install_paths(tmp_path):
    for arm, tag in probe.ARMS.items():
        root = tmp_path / arm
        root.mkdir()
        cfg = probe.read(probe.suite(root, arm))
        assert (root / "SKILL.md").exists() == bool(tag)
        if tag:
            assert cfg["skills"][0]["target"] == str(probe.SKILL.parent)
            assert (root / "SKILL.md").read_bytes() == (
                probe.DATA / "skills" / tag / "SKILL.md"
            ).read_bytes()
        else:
            assert cfg["skills"] == []
        for path in cfg["cases"]["files"]:
            case = probe.read(root / path)
            assert case["input"] == {"prompt": probe.prompt(case["id"])}
            assert case["judge"]["type"] == "script"
            assert not (root / "dev_keys.json").exists()


def test_gate_needs_evidence_not_only_an_exit_code():
    delta = {
        "coverage": {"shared": 3, "added": 0, "removed": 0},
        "cases": {
            "fixed": [{"case_id": "dev02"}],
            "regressed": [{"case_id": "dev03"}],
            "unchanged": [{"case_id": "dev01"}],
        },
        "run": {"delta": {"pass_count": 0}},
    }
    comparison = {"comparisons": [delta], "gates": {"passed": False}}
    assert probe.verify_comparison(comparison)["regressed"] == ["dev03"]
    delta["cases"]["regressed"] = []
    with pytest.raises(ValueError):
        probe.verify_comparison(comparison)


def test_langfuse_refuses_existing_skills_and_verifies_file_content():
    with pytest.raises(ValueError, match="empty"):
        lf.register(lambda path: {"meta": {"totalItems": 1}}, {})
    files = {1: "one", 2: "two"}
    moves = []

    def request(path, data=None, method=None):
        if path == "skills" and not data:
            return {"meta": {"totalItems": 0}}
        if path == "skills":
            return {"name": lf.NAME, "version": 1 if data["files"][0]["content"] == "one" else 2}
        if method == "PATCH":
            assert data == {"labels": ["fixture-release"]}
            moves.append(int(path[-1]))
            return
        text = files[moves[-1]]
        digest = base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        return {
            "version": moves[-1],
            "files": [{"path": "SKILL.md", "content": text, "sha256Hash": digest}],
        }

    lf.register(request, files)
    assert moves == [1, 2, 1]


def test_replay_rejects_wrong_trace_and_wrong_score():
    span = {
        "spanId": "id",
        "traceId": "trace",
        "name": "test",
        "attributes": [
            {"key": "langfuse.observation." + k, "value": {"stringValue": v}}
            for k, v in (("input", "input"), ("output", json.dumps(1)), ("type", "generation"))
        ],
    }
    obs = {
        "id": "id",
        "traceId": "trace",
        "parentObservationId": None,
        "name": "test",
        "type": "GENERATION",
        "input": "input",
        "output": "1",
    }
    score = {
        "observationId": "id",
        "traceId": "trace",
        "value": 1,
        "name": "grade",
        "comment": "C-dev01",
    }
    actual = {**score, "subject": {"kind": "observation", "id": "id", "traceId": "trace"}}
    assert not lf.verify_replay([span], [score], [], [])
    assert lf.verify_replay([span], [score], [obs], [actual])
    with pytest.raises(ValueError, match="score"):
        lf.verify_replay([span], [score], [obs], [{**actual, "value": 0}])
    with pytest.raises(ValueError, match="trace"):
        lf.verify_replay([span], [score], [{**obs, "traceId": "other"}], [actual])
