"""Check the fourth pack's exported evidence without rerunning Harbor."""

import json
from collections import Counter
from hashlib import sha256
from itertools import product
from pathlib import Path

from packages.evaluation.comparison import fingerprint

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "examples/skill-packs/cold-receipt"
FOLDER = ROOT / "docs/checkpoints/2026-12-28/evaluation-jobs-v2"


def test_fourth_pack_delivery():
    expected = {
        x["id"]: x for x in map(json.loads, (PACK / "dataset.jsonl").read_text().splitlines())
    }
    # Independently verify the example's reference and known fixture mistakes.
    assert expected["dock-01"]["input"]["封签破损"]
    assert expected["dock-01"]["expected"] == {"处置": "暂存", "可入库箱数": 0, "待复核箱数": 36}
    assert expected["dock-02"]["expected"]["可入库箱数"] == 50 - (7 + 4 - 3)
    assert expected["log-04"]["expected"]["合计箱数"] == 17 + 26
    fingerprints = set()
    outcomes = {}
    for source in ("imported", "simulation"):
        summary = json.loads((FOLDER / source / "summary.json").read_text())
        content = (FOLDER / source / "export.json").read_text()
        result = json.loads(content)
        assert not any(
            t in content for t in ('"expected":', '"expected_answer":', "/Users/", "api_key")
        )
        assert summary["export_sha"] == fingerprint(result)
        fingerprints.add(summary["runtime_sha"])
        for name, digest in summary["manifest"].items():
            assert sha256((PACK / name).read_bytes()).hexdigest() == digest
        report = result["report"]
        assert report["complete"] and report["valid"] == report["planned"] == 32
        assert report["offline"] == {"external_calls": 0, "micro_cny": 0}
        assert report["source"] == source and report["totals"] is report["model"] is None
        assert len(result["comparisons"]) == 6
        assert all(p["metrics"]["comparable"] == 8 for p in result["comparisons"])
        grades = {}
        rows = result["trials"]
        for t in rows:
            key = t["key"]
            uid = key["case"]
            arm = key["candidate"]
            assert t["input"] == expected[uid]["input"]
            obj = json.loads(t["answer"])
            gold = expected[uid]["expected"]
            assert t["passed"] == (obj == gold)
            assert (uid in ("dock-02", "log-03")) == t["passed"]
            grades[uid, arm, key["repeat"]] = t["passed"]
            if source == "imported" or arm in "AB":
                assert t["execution"] is t["route"] is None and not t["events"]
                continue
            assert t["execution"]["readback"] == "verified"
            assert t["file_sha256"] == sha256(t["answer"].encode()).hexdigest()
            assert t["events"][-1]["tool"] == "read" and t["events"][-1]["file"] == "result.json"
            assert t["delivery"]["status"] == "full_match"
            assert (t["offline_file_check"]["outcome"] == "missed_wrong") == (uid == "log-04")
        assert set(grades) == set(product(expected, "ABCD", (1, 2)))
        outcomes[source] = grades
        if source == "simulation":
            routes = Counter(t["route"]["outcome"] for t in rows if t["route"])
            assert routes == {"loaded": 2, "missed": 2, "false_trigger": 2, "not_triggered": 2}
            assert sum(t["execution"] is not None for t in rows) == 16
            assert sum(len(t["call_numbers"]) for t in rows) == 68
    assert len(fingerprints) == 1 and outcomes["simulation"] == outcomes["imported"]
