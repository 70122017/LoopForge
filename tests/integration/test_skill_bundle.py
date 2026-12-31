"""Exercise the pack interface without an API key, OpenCode or sandbox permissions."""

import json
from pathlib import Path
from shutil import copytree

import pytest

from packages.evaluation.skill_bundle import Bundle, encode, imported, report
from scripts import skill_eval as cli
from scripts import skill_gateway as gateway
from scripts import skill_runtime as runtime
from scripts.skill_sandbox import Fixture, scripted, staged_rows

BASE = Path(__file__).resolve().parents[2]
PACKS = BASE / "examples/skill-packs"
OLD = BASE / "docs/checkpoints/2026-12-28/harness-matrix-02"


def test_four_arm_replay_by_trial(tmp_path):
    old = {encode(t["key"]): t for t in cli.load(OLD / "trials.json")}
    assert len(old) == 128
    for name in ("rental", "airing"):
        out = tmp_path / name
        stat = cli.execute(Bundle(PACKS / name), out, archive=OLD)
        assert stat["complete"] and stat["planned"] == stat["valid"] == 64
        assert stat["mode"] == "replay" and not stat["complete_live_comparison"]
        for row in cli.load(out / "trials.json"):
            prior = old.pop(encode(row["key"]))
            for f in (
                "answer_sha",
                "fields",
                "extra",
                "status",
                "passed",
                "trace",
                "source",
                "official",
            ):
                assert prior[f] == row[f], (row["key"], f)
            if row["key"]["candidate"] == "D":
                assert row["routing"]["outcome"] == prior["routing"]["outcome"]
    assert not old


@pytest.fixture
def pack(tmp_path):
    return copytree(PACKS / "airing", tmp_path / "pack")


def test_skill_change_invalidates_import_and_archive(pack, tmp_path):
    source = Bundle(pack)
    old = list(cli.template(source.plan("imported")))
    path = pack / "SKILL.md"
    path.write_text(path.read_text() + "\nchanged")
    with pytest.raises(ValueError, match="archive plan"):
        cli.execute(Bundle(pack), tmp_path / "out", archive=OLD)
    b = Bundle(pack)
    plan = b.plan("imported")
    rows = list(imported(b, plan, [dict(old[0], answer="{}")]))
    verdict = report(plan, rows, {})
    assert not verdict["complete"]
    assert {r["status"] for r in verdict["issues"]} == {"missing", "contract_mismatch"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("expected", {"other": True}),
        ("prompt", "Changed"),
        ("should_trigger", False),
        ("input", {"x": 1}),
    ],
)
def test_archive_rejects_drift(pack, tmp_path, field, value):
    path = pack / "dataset.jsonl"
    lines = path.read_text().splitlines()
    lines[0] = encode({**json.loads(lines[0]), field: value})
    path.write_text("\n".join(lines))
    with pytest.raises(ValueError, match="archive task"):
        cli.execute(Bundle(pack), tmp_path / "check", archive=OLD)


@pytest.mark.parametrize(
    "grader,gold,answer,bad",
    [
        ("strict_json", {"amount": 1}, '{"amount":1}', '{"amount":true}'),
        ("strict_json", {"n": 1}, '{"n":1}', '{"n":0,"n":1}'),
        ("json", {"x": [1]}, '{"x":[1]}', '{"x":[false]}'),
        ("exact", "blue", "blue", "red"),
        ("numeric", 1, "1.0", "1.01"),
        ("rules", {"contains": ["ok"]}, "ok", "wrong"),
    ],
)
def test_import_and_pair(pack, tmp_path, grader, gold, answer, bad):
    (pack / "config.yaml").write_text(
        f"version: 1\nbusiness: demo\nrepeats: 1\nmodel: m\ngrader: {grader}\n"
    )
    (pack / "dataset.jsonl").write_text(
        encode(
            {
                "id": "doc-9",
                "family": "doc",
                "prompt": "return value",
                "input": {},
                "expected": gold,
                "should_trigger": False,
            }
        )
    )
    b = Bundle(pack)
    cli.execute(b, tmp_path / "plan")
    blanks = (tmp_path / "plan/responses.jsonl").read_text().splitlines()
    res = [dict(json.loads(s), answer=(answer if i % 2 else bad)) for i, s in enumerate(blanks)]
    f = tmp_path / "output.jsonl"
    f.write_text("".join(encode(r) + "\n" for r in reversed(res)))
    summary = cli.execute(b, tmp_path / "report", responses=f)
    assert summary["complete"] and summary["passed"] == 2
    assert "routing" not in summary["candidates"]["D"]
    f.write_text(encode(res[0]) + "\n" + encode(res[0]))
    summary = cli.execute(b, tmp_path / "incomplete", responses=f)
    assert not summary["complete"] and not summary["valid"]
    assert {i["status"] for i in summary["issues"]} == {"missing", "duplicate"}


def test_custom_grader_requires_opt_in(pack):
    p = pack / "config.yaml"
    p.write_text(p.read_text().replace("strict_json", "custom"))
    (pack / "evaluator.py").write_text('def grade(answer, expected): return answer=="ok"')
    with pytest.raises(ValueError, match="trust-evaluator"):
        Bundle(pack)
    b = Bundle(pack, trust_evaluator=True)
    key, c = next(b.plan("imported").expected())
    assert b.score(key, c, "ok").passed and not b.score(key, c, "bad").passed


def test_duplicate_key_and_unsafe_id(pack):
    file = pack / "dataset.jsonl"
    original = file.read_text()
    for contents in (
        original + original,
        original.replace("a11", "../foo"),
        original.replace('{"id":', '{"id":"x","id":'),
    ):
        file.write_text(contents)
        with pytest.raises(ValueError):
            Bundle(pack)
    file.write_text(original)
    config = pack / "config.yaml"
    config.write_text(config.read_text() + "repeats: 4\n")
    with pytest.raises(ValueError, match="duplicate"):
        Bundle(pack)


def test_stage_and_mock_transport(tmp_path):
    b = Bundle(PACKS / "rental")
    runtime.stage(tmp_path, b.name, b.skill, staged_rows(b), snapshot=True)
    path = tmp_path / b.name / "evals"
    for item in b.items.values():
        assert cli.load(path / "files" / item.id / "request.json") == item.input
    job = "demo-opencode-with-book-5-attempt003"
    pattern = gateway.job_pattern([job])
    root = Path("/private/tmp/lf-skill-test")
    prefix = f"{root}/output/_harbor-jobs/{job}/x/local-environment"
    body = {
        "messages": [
            {"content": f"You are opencode, {prefix}/workspace input/book-5/request.json"}
        ],
        "tools": [{"function": {"name": tool}} for tool in ("read", "write", "skill")],
    }
    name, payload = gateway.package(body, root, pattern)
    assert name == job
    assert gateway.targets(job)["read"][0] == "input/book-5/request.json"
    response = scripted(payload, {"book-5": Fixture(case="book-5", answer="{}", load_skill=False)})
    assert response["usage"]["total_tokens"] == 0
    assert response["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read"
    with pytest.raises(ValueError, match="unknown job"):
        gateway.package(body, root)
    with pytest.raises(ValueError, match="unknown job"):
        gateway.package(body, root, gateway.job_pattern([job.replace("003", "004")]))
