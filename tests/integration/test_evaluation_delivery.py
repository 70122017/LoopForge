"""Exercise the shipped cold-chain example with a real, separate offline worker."""

import json
import os
import subprocess
import sys
from itertools import combinations, product
from pathlib import Path

from packages.evaluation.comparison import fingerprint

ROOT = Path(__file__).resolve().parents[2]


def test_cold_receipt_handoff(tmp_path):
    pack = ROOT / "examples/skill-packs/cold-receipt"
    baseline = ROOT / "docs/checkpoints/2026-12-29/evaluation-review/cold-import.json"
    out = tmp_path / "imported"
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "scripts.evaluation_job_check",
            str(pack),
            "--mode",
            "imported",
            "--out",
            str(out),
        ],
        cwd=ROOT,
        env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
        check=True,
        timeout=120,
    )
    expected = json.loads(baseline.read_bytes())
    summary = json.loads((out / "summary.json").read_bytes())
    export = json.loads((out / "export.json").read_bytes())
    assert fingerprint(export) == summary["export_sha"]
    for field in ("business", "mode", "manifest", "trials", "agents", "offline", "passed"):
        assert summary[field] == expected[field], field
    assert export["report"]["complete"] is True
    assert export["report"]["offline"] == {"external_calls": 0, "micro_cny": 0}
    assert {(p["before"], p["after"]) for p in export["comparisons"]} == set(
        combinations("ABCD", 2)
    )
    cases = {
        json.loads(line)["case"] for line in (pack / "fixture.jsonl").read_bytes().splitlines()
    }
    rows = export["trials"]
    assert len(rows) == 32
    assert {(r["variant"], r["key"]["case"], r["key"]["repeat"]) for r in rows} == set(
        product("ABCD", cases, (1, 2))
    )
