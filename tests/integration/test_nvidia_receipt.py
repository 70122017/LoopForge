"""Recompute the two recorded file rewards locally. No evaluator install or network."""

import hashlib
import json
import runpy
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "examples/benchmark/receipt-check"
RECEIPT = ROOT / "docs/checkpoints/2026-12-25/receipt-check.json"


@pytest.fixture
def workspace(tmp_path):
    shutil.copytree(SKILL / "evals/files", tmp_path / "input")
    return tmp_path, runpy.run_path(str(SKILL / "evals/grader.py"))["verify"]


def test_recorded_actions_and_budget(workspace):
    root, verify = workspace
    data = json.loads(RECEIPT.read_text())
    for name, digest in data["input_sha256"].items():
        assert hashlib.sha256((SKILL / name).read_bytes()).hexdigest() == digest
    requests = data["requests"]
    assert len(requests) == 10
    for request in requests:
        if request["status"] == 200:
            assert request["model"] == "deepseek-flash"
            assert request["micro"] == request["input"] * 2 + request["output"] * 8
        else:
            assert request == {"status": "timeout_reserved", "micro": 48156}
    assert sum(r["micro"] for r in requests) == data["estimated_max_micro_cny"] == 100680

    for arm, expected in (("with", ["skill", "read", "write"]), ("without", ["read", "write"])):
        record = data["arms"][arm]
        actions = record["tools"]
        assert [a["tool"] for a in actions] == expected
        assert all(a["status"] == "completed" for a in actions)
        if arm == "with":
            assert actions[0]["input"]["name"] == "receipt-check"
        assert actions[-2]["input"]["filePath"] == "input/one/rows.json"
        assert actions[-1]["input"]["filePath"] == "result.json"
        result = root / "result.json"
        result.write_text(actions[-1]["input"]["content"])
        reward = verify(root)
        assert {"overall": reward["overall"], **reward["custom_metrics"]} == record["reward"]
        assert reward["overall"] == 1
        result.unlink()


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "200",
        '{"total_cents":200.0}',
        '{"total_cents":1100}',
        '{"total_cents":0,"total_cents":200}',
        '{"total_cents":200,"extra":1}',
    ],
)
def test_grader_rejects_bad_files(workspace, invalid):
    root, verify = workspace
    assert verify(root)["overall"] == 0
    (root / "result.json").write_text(invalid)
    assert verify(root)["overall"] == 0
    (root / "result.json").write_text('{"total_cents":200}')
    (root / "input/one/rows.json").write_text("[]")
    assert verify(root)["overall"] == 0
