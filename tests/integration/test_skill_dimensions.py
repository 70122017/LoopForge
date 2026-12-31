"""Exercise the real and scripted archives without a gateway or a model."""

import socket
import subprocess
from collections import Counter
from pathlib import Path
from shutil import copytree

import pytest

from packages.evaluation.skill_bundle import encode, lines
from scripts import skill_dimensions as d

ROOT = Path(__file__).resolve().parents[2]
PACKS = ROOT / "examples/skill-packs"
BASE = ROOT / "docs/checkpoints/2026-12-28"
HISTORY = BASE / "harness-matrix-02"
P0 = BASE / "skill-packs-01"
FUND = P0 / "fund-election"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("no network or sandbox allowed during replay")

    monkeypatch.setattr(socket, "socket", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)


def test_historical_reconciliation(tmp_path):
    totals = Counter()
    original = d.load(HISTORY / "summary.json")
    prior = {
        r["trace_sha"]: r
        for r in d.load(BASE / "harness-delivery-01/review/archive.json")["trials"]
    }
    reports = []
    for name in ("rental", "airing"):
        out = tmp_path / name
        s = d.run(PACKS / name, out, history=HISTORY)
        assert s["valid"] == s["planned"] == 64 and s["complete"]
        assert s["mode"] == "replay" and s["offline"] == {"external_calls": 0, "micro_cny": 0}
        assert (
            s["assessments"]["model"]["status"]
            == s["assessments"]["human"]["status"]
            == "not_assessed"
        )
        reports.append(s)
        rows = list(lines(out / "evidence.jsonl"))
        assert len({r["subject_sha"] for r in rows}) == 64
        grades = {r["contract"]: r for r in d.load(P0 / name / "trials.json")}
        for row in rows:
            g = row["grade"]
            old = grades.pop(g["contract"])
            assert g == {k: v for k, v in old.items() if k != "usage"}
            assert len(row["call_numbers"]) == row["usage"]["calls"]
            if g["source"] == "text":
                assert row["delivery"] is row["route"] is row["execution"] is None
                continue
            before = prior.pop(g["trace"])
            assert row["delivery"] == {k: v for k, v in before["delivery"].items() if k != "file"}
            assert row["execution"]["readback"] == before["readback"]
        assert not grades
        assert s["arms"]["C"]["routing"] is None
        route = s["arms"]["D"]["routing"]
        assert (route["loaded"], route["false_trigger"], route["missed"]) == (8, 4, 0)
        assert route["positive_pass_after_load"] == {"rental": 1, "airing": 6}[name]
        assert route["first_attempt"] == {"same_message": 12, "not_attempted": 4}
        for arm, item in s["arms"].items():
            if arm in "CD":
                assert item["execution"]["readback"] == {"not_read": 16}
                assert item["execution"]["recovery_rate"] is None
                assert item["execution"]["input_preserved"] == 16
            for k in ("calls", "micro_cny", "input", "output"):
                totals[k] += item["historical_cost"][k]
    assert not prior
    assert totals == {"calls": 256, "micro_cny": 1404930, "input": 658945, "output": 10880}
    for arm, orig in original["candidates"].items():
        pair = [s["arms"][arm] for s in reports]
        for k in ("calls", "micro_cny", "input", "output", "seconds"):
            assert sum(r["historical_cost"][k] for r in pair) == pytest.approx(orig["usage"][k])
        for k in ("passed", "fields", "correct_fields", "valid"):
            assert sum(r["business"][k] for r in pair) == orig[k]
    for i, comparison in enumerate(original["comparisons"]):
        for k, value in comparison.items():
            if type(value) is int:
                assert sum(s["comparisons"][i][k] for s in reports) == value


def test_simulation_and_import_are_separate(tmp_path):
    pack = PACKS / "fund-election"
    sim = d.run(pack, tmp_path / "s", simulated=FUND)
    text = d.run(pack, tmp_path / "i", responses=FUND / "responses.jsonl")
    assert sim["mode"] == "simulation" and text["mode"] == "imported"
    assert sim["valid"] == text["valid"] == 16
    for arm, metrics in sim["arms"].items():
        other = text["arms"][arm]
        assert metrics["business"] == other["business"]
        assert metrics["business"]["field_outcomes"] == {
            "correct": 4,
            "wrong_value": 1,
            "wrong_type": 1,
        }
        assert metrics["business"]["mixed"] is None
        assert metrics["historical_cost"] is other["historical_cost"] is None
        assert other["delivery"] is other["execution"] is other["routing"] is None
        if arm in "CD":
            assert metrics["execution"]["readback"] == {"verified": 4}
            assert metrics["delivery"]["consistent_but_incorrect"] == 2
    assert sim["arms"]["D"]["routing"]["first_attempt"] == {"after_input": 2, "not_attempted": 2}


def test_ratings_belong_to_actual_answer_and_do_not_replace_it(tmp_path):
    pack = PACKS / "fund-election"
    file = FUND / "responses.jsonl"
    base = d.run(pack, tmp_path / "base", responses=file)
    subject = next(lines(tmp_path / "base/evidence.jsonl"))
    mark = {
        "subject_sha": subject["subject_sha"],
        "kind": "human",
        "reviewer": "test-reviewer",
        "score": 0.2,
        "is_correct": False,
        "rubric": "v1",
        "reasoning": "synthetic check",
    }
    model = {**mark, "kind": "model", "reviewer": "test-model", "score": 1.0, "is_correct": True}
    path = tmp_path / "reviews"
    path.write_text(encode(mark) + "\n" + encode(model))
    report = d.run(pack, tmp_path / "votes", responses=file, assessments=path)
    assert report["arms"] == base["arms"]
    assert report["assessments"]["matched_rubrics"] == {"subjects_and_rubrics": 1, "disputed": 1}
    assert report["assessments"]["human"]["coverage"] == 1 / 16
    assert next(lines(tmp_path / "votes/evidence.jsonl"))["assessments"] == [
        {**mark, "errors": []},
        {**model, "errors": []},
    ]
    changed = tmp_path / "changed"
    rows = list(lines(file))
    for row in rows:
        row["answer"] = "{}"
    changed.write_text("\n".join(map(encode, rows)))
    with pytest.raises(ValueError, match="unmatched"):
        d.run(pack, tmp_path / "stale", responses=changed, assessments=path)
    for i, bad in enumerate(
        (
            [mark, mark],
            [{**mark, "score": 1.1}],
            [{**mark, "is_correct": 1}],
            [{**mark, "reasoning": " "}],
            [{**model, "reviewer": ""}],
        )
    ):
        path.write_text("\n".join(map(encode, bad)))
        with pytest.raises(ValueError):
            d.run(pack, tmp_path / f"err{i}", responses=file, assessments=path)


def test_missing_and_duplicate_import(tmp_path):
    path = tmp_path / "rows"
    rows = list(lines(FUND / "responses.jsonl"))
    rows[0] = rows[1]
    path.write_text("\n".join(map(encode, rows)))
    s = d.run(PACKS / "fund-election", tmp_path / "out", responses=path)
    assert not s["complete"] and s["valid"] == 14
    assert {i["status"] for i in s["issues"]} == {"duplicate", "missing"}


def test_classify_execution_errors(tmp_path):
    src = copytree(FUND, tmp_path / "receipts")
    data = d.load(src / "agent.json")
    records = data["records"]
    records[0]["error"] = "AgentTimeoutError"
    records[1]["events"][0]["success"] = False
    records[2]["trace_sha"] = None
    records[3]["error"] = "VerifierError"
    records[4]["reward"]["input_preserved"] = 0
    records.pop()
    d.cli.save(src / "agent.json", data)
    out = tmp_path / "review"
    with pytest.raises(ValueError, match="incomplete agent receipts"):
        d.run(PACKS / "fund-election", out, simulated=src)
    problems = d.load(out / "integrity.json")
    assert not problems["complete"] and not (out / "dimensions.json").exists()
    assert {reason for issue in problems["issues"] for reason in issue["reasons"]} == {
        "timeout",
        "tool_failure",
        "missing_trace",
        "grader_failure",
        "input_changed",
        "missing",
    }


@pytest.mark.parametrize(
    "name", ["provider.jsonl", "tool_turns.json", "direct.jsonl", "agent.json", "replies.json"]
)
def test_evidence_tampering(tmp_path, name):
    src = copytree(HISTORY, tmp_path / "raw")
    f = src / name
    if f.suffix == ".jsonl":
        data = list(lines(f))
        data[0]["input"] = 12345
        f.write_text("\n".join(map(encode, data)))
    else:
        data = d.load(f)
        if name == "tool_turns.json":
            data[0]["repeat"] = 55
        else:
            data["drift"] = True
        d.cli.save(f, data)
    with pytest.raises(ValueError):
        d.run(PACKS / "rental", tmp_path / "out", history=src)
    assert not (tmp_path / "out/dimensions.json").exists()


def test_sources_and_byte_replay(tmp_path):
    src = copytree(HISTORY, tmp_path / "data")
    a, b = tmp_path / "a", tmp_path / "b"
    d.run(PACKS / "airing", a, history=src)
    d.run(PACKS / "airing", b, history=src, lock=a / "sources.json")
    for p in a.iterdir():
        assert p.read_bytes() == (b / p.name).read_bytes()
    f = src / "tool_turns.json"
    f.write_text(f.read_text() + "\n")
    with pytest.raises(ValueError, match="fingerprint"):
        d.run(PACKS / "airing", tmp_path / "changed", history=src, lock=a / "sources.json")


def test_blind_reviewer_input_and_unavailable_cost(tmp_path):
    out = tmp_path / "sim"
    d.run(PACKS / "fund-election", out, simulated=FUND)
    inputs = list(lines(out / "review_inputs.jsonl"))
    by_hash = {r["subject_sha"]: r for r in lines(out / "evidence.jsonl")}
    assert len(inputs) == len(by_hash) == 16
    for item in inputs:
        assert not {"grade", "candidate", "assessments", "passed"} & item.keys()
        assert item["answer"] == by_hash[item["subject_sha"]]["answer"]
    assert all(
        line.endswith("\t\t\t\t") for line in (out / "overview.tsv").read_text().splitlines()[1:]
    )


def test_simulation_drift_cannot_be_recorded_as_a_new_real_answer(tmp_path):
    src = copytree(FUND, tmp_path / "raw")
    replies = d.load(src / "replies.json")
    next(iter(replies.values()))["file_sha256"] = "0" * 64
    d.cli.save(src / "replies.json", replies)
    with pytest.raises(ValueError, match="unverified"):
        d.run(PACKS / "fund-election", tmp_path / "report", simulated=src)
    assert not (tmp_path / "report/overview.tsv").exists()
