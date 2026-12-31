"""Paired replay, case isolation and one-shot evaluation with no external calls."""

import asyncio
import gzip
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import retention_review as review
from packages.benchmark import retention_study as study


def test_repaired_calendar_and_new_holdout():
    pytest.importorskip("skillopt")
    spec = study.plan()
    assert spec["max_calls"] == 9248 == 4 * spec["training_cap"][0] + 2 * spec["test_cap"][0]
    assert spec["max_micro"] == 31000000 == 4 * spec["training_cap"][1] + 2 * spec["test_cap"][1]
    for n, t in spec["tasks"].items():
        old = study.cases.task(n)["cases"]
        cases = t["cases"]
        assert Counter(k[0] for k in cases) == {"D": 64, "V": 12, "T": 32}
        assert [k for k in cases if not k.startswith("T") and cases[k] != old[k]] == (
            ["D38"] if n == "airing" else []
        )
        seen = {tuple(sorted(study.numbers(r["question"]))) for r in old.values()}
        for k, row in cases.items():
            if k.startswith("T"):
                signature = tuple(sorted(study.numbers(row["question"])))
                assert signature not in seen
                seen.add(signature)
            assert study.base.site.score(study.base.site.GRADER, row, row["expected_answer"])["ok"]


def test_paired_retention(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", study.replay.deny)
    root = tmp_path / "mock"
    asyncio.run(study.execute(root, study.plan()))
    record = review.base.collect(root, study.VERSIONS)
    out = tmp_path / "report"
    summary = review.export(record, out)
    assert (
        review.assess(json.loads(gzip.decompress((out / "receipts.json.gz").read_bytes())))
        == summary
    )
    assert summary["total"]["requests"] == summary["total"]["logical"] - sum(
        g["shared"] for g in summary["businesses"].values()
    )
    for n, g in summary["businesses"].items():
        assert g["shared"] > 28
        assert g["test_usage"]["requests"] == 32 * len(set(record["frozen"][n].values()))
        for arm in g["arms"].values():
            assert len(arm["combinations"]) == 4
            assert arm["step2"]["correct"] == arm["after2"]["before"]
            assert arm["after2"]["correct"] == arm["final"]["correct"]
    record["results"]["rental"]["v2"]["receipts"][30]["content"] += " "
    with pytest.raises(study.base.site.StopSearch, match="non-identical prefix"):
        review.assess(record)
