"""Offline checks for the direct / SkillOpt / verified SkillOpt experiment."""

import asyncio
import gzip
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import paired_review as review
from packages.benchmark import paired_study as study


def test_partitions_and_limits():
    pytest.importorskip("skillopt")
    spec = study.plan()
    assert spec["training_cap"] == [1600, 5_000_000]
    assert spec["test_cap"] == [224, 1_500_000]
    assert spec["max_calls"] == 6 * 1600 + 2 * 224
    assert spec["max_micro"] == 6 * 5_000_000 + 3_000_000
    for p in spec["tasks"].values():
        rows = p["cases"]
        assert Counter(k[0] for k in rows) == {"D": 16, "V": 12, "T": 32}
        assert len({row["question"] for row in rows.values()}) == 60
        assert (
            len({(row["partition"], row["family_id"]) for row in rows.values()})
            == len({row["family_id"] for row in rows.values()})
            == 15
        )
        for row in rows.values():
            assert review.site.score(review.site.GRADER, row, row["expected_answer"])["ok"]


def test_loss_in_an_already_incorrect_case_and_relapse_denominator():
    def record(*checks):
        return {"T01": {"ok": 0, "checks": list(checks)}}

    start = record("/a")
    mid = record("/a", "/b")
    assert review.relapse([start, mid])["observed_repairs"] == 0
    assert review.relapse([start, mid, start]) == {"observed_repairs": 1, "relapsed": ["T01/b"]}
    assert review.compare(mid, start)["fields"] == 1
    assert review.compare(mid, start)["regressed"] == []
    assert review.training_delta(mid, start, mid)["recovered_by_final"] == ["T01/b"]


def test_freeze_ledgers_and_separation(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    root = tmp_path / "run"

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    original = study.Meter.simulate

    def inspect(self, request, idx):
        if self.frozen:
            assert idx.startswith("T") and (root / "freeze.json").is_file()
            assert len(list(root.glob("*/*/search.json"))) == 6
        else:
            assert not any(k.startswith("T") for k in self.p["cases"])
            if not idx:
                assert all(
                    v["question"] not in request.content.decode()
                    for k, v in self.p["cases"].items()
                    if k.startswith("V")
                )
        return original(self, request, idx)

    monkeypatch.setattr(study.Meter, "simulate", inspect)
    asyncio.run(study.execute(root, study.plan()))
    record = review.collect(root)
    archive = tmp_path / "archive"
    summary = review.export(record, archive)
    assert (
        review.assess(json.loads(gzip.decompress((archive / "receipts.json.gz").read_bytes())))
        == summary
    )
    for n, group in summary["businesses"].items():
        assert group["test_usage"]["requests"] == 32 * len(set(record["frozen"][n].values()))
        for a, path in group["arms"].items():
            assert len(path["training"]) == 4
            assert path["usage"]["logical"] - path["usage"]["requests"] == (0 if a == "B" else 28)
            assert ("probes" in path) == (a == "C")
    record["results"]["rental"]["A"]["receipts"][0]["content"] += " "
    with pytest.raises(study.site.StopSearch, match="non-identical baseline"):
        review.assess(record)
