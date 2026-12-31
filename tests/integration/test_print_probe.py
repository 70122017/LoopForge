"""The only non-mocked calls are in the explicitly authorized CLI run."""

import asyncio
import gzip
import json

import httpx
import pytest

from packages.benchmark import print_probe as trial
from packages.benchmark.print_probe_review import report


def test_first_step_replay(monkeypatch, tmp_path):
    pytest.importorskip("skillopt")

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    archive = json.loads(gzip.decompress((trial.ARCHIVE / "receipts.json.gz").read_bytes()))
    assert archive["plan"] == trial.protocol()
    actual = archive["result"]
    rerun = asyncio.run(trial.run(tmp_path / "offline", replay=actual["receipts"]))
    assert (
        rerun["trace"]["attempts"][0]["verification"]
        == actual["trace"]["attempts"][0]["verification"]
    )
    assert rerun["versions"] == actual["versions"]
    assert rerun["retained"] == actual["retained"]
    assert len(rerun["receipts"]) == len(actual["receipts"])
    summary = report(actual)
    assert summary == json.loads((trial.ARCHIVE / "summary.json").read_text())
    assert summary["requests"] <= 600 and summary["peak_micro"] <= 3_000_000
    assert summary["replayed"] == 44 and not summary["independent_acceptance"]
    assert len(summary["trial_results"]) == 16
    assert summary["results"]["historical"]["D"]["regressed"] == ["D03", "D21"]
    assert summary["results"]["historical"]["V"]["correct"] == 3
    assert summary["phases"]["candidate"] == 40
    assert all(
        c["case"] is None or c["case"][0] in "DM"
        for c in actual["receipts"][44:]
        if c["phase"] != "candidate"
    )


def test_conflicting_suggestions_and_damage():
    from packages.benchmark.epoch_coverage import printing

    result = json.loads(gzip.decompress((trial.ARCHIVE / "receipts.json.gz").read_bytes()))[
        "result"
    ]
    summary = report(result)
    by_source = {c["source"]: c for c in summary["trial_results"]}
    assert [by_source[k]["overlap"] for k in ("41.1", "42.1", "43.1", "44.1")] == [9, 0, 0, 0]
    formula = "已印数 − 缺页数 − 污点数 + 两者都有数 + 已修复合格数"
    for r in result["receipts"][463:465]:
        assert formula in json.loads(r["content"])["revise_suggestions"][0]["instruction"]
    assert formula in summary["selected"][0]["instruction"]
    assert formula in result["versions"]["1"]
    assert summary["official_action"] == "accept_new_best"
    verified = summary["results"]["verified"]
    assert verified["D"]["regressed"] == ["D03", "D21"]
    assert len(verified["D"]["lost_fields"]) == 6 and not verified["V"]["lost_fields"]
    assert (verified["D"]["correct"], verified["V"]["correct"]) == (12, 7)
    task, _, _ = trial.source()
    counts = []
    for row in result["receipts"]:
        if row["phase"] != "candidate":
            continue
        facts, ref, _ = printing(task["cases"][row["case"]]["question"])
        diff = ref["合格"] - json.loads(row["content"])["合格"]
        if diff:
            counts.append(diff == facts[5])
    assert len(counts) == 11 and sum(counts) == 10
    (mixed,) = summary["mixed_cases"]
    facts, ref, _ = printing(mixed["question"])
    assert ref == json.loads(mixed["provisional_reference"])
    assert facts[:-1] == printing(task["cases"]["D19"]["question"])[0][:-1]
    assert all(x["mixed"] == 0 for x in by_source.values())
    assert summary["merged_mixed"]["correct"] == 0
