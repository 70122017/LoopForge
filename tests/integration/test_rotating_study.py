"""Check the paired DataLoader experiment without network calls."""

import asyncio
import gzip
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import rotating_review as review
from packages.benchmark import rotating_study as study


def test_pools_and_limits():
    pytest.importorskip("skillopt")
    spec = study.plan()
    assert spec["training_cap"] == [2200, 7_000_000]
    assert spec["test_cap"] == [160, 1_500_000]
    assert spec["max_calls"] == 4 * 2200 + 2 * 160
    assert spec["max_micro"] == 4 * 7_000_000 + 3_000_000
    for name, t in spec["tasks"].items():
        old = study.prior.plan()["tasks"][name]["cases"]
        rows = t["cases"]
        assert Counter(k[0] for k in rows) == {"D": 64, "V": 12, "T": 32}
        assert len({v["question"] for v in rows.values()}) == 108
        assert not {v["question"] for k, v in old.items() if k.startswith("T")} & {
            v["question"] for v in rows.values()
        }
        for k, r in study.training(t, "A")["cases"].items():
            assert old[k] == r
        for row in rows.values():
            assert study.site.score(study.site.GRADER, row, row["expected_answer"])["ok"]


def test_rotation_audit(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    root = tmp_path / "run"

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    original = study.Meter.simulate

    def inspect(self, request, idx):
        if self.frozen:
            assert idx.startswith("T") and (root / "freeze.json").is_file()
            assert len(list(root.glob("*/*/search.json"))) == 4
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
    sensitivity = summary["businesses"]["airing"]["calendar_sensitivity"]
    assert sensitivity["invalid"] == ["D38", "T06"]
    assert sensitivity["holdout_size"] == 31
    for n, group in summary["businesses"].items():
        assert group["test_usage"]["requests"] == 32 * len(set(record["frozen"][n].values()))
        for a, path in group["arms"].items():
            assert path["usage"]["logical"] - path["usage"]["requests"] == (0 if a == "B" else 28)
            seen = set()
            assert len(path["training"]) == 4
            for i, step in enumerate(path["training"], 1):
                seen.update(step["reflection"])
                assert len(seen) == (16 * i if a == "B" else 16)
    record["results"]["rental"]["A"]["receipts"][0]["content"] += " "
    with pytest.raises(study.site.StopSearch, match="different baseline"):
        review.assess(record)


def test_replay_checks_attempt_before_network(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    from packages.benchmark import rotating_recovery as recovery
    from packages.benchmark.materials import digest

    async def deny(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    root = tmp_path / "interrupted"
    monkeypatch.setattr(study, "OUT", root)
    monkeypatch.setattr(recovery, "MISSING", {("airing", "B"): 6})
    spec = study.plan()
    slot = root / "airing" / "B" / "call-006"
    slot.mkdir(parents=True)
    study.write(root / "plan.json", spec)
    task = spec["tasks"]["airing"]
    for i in range(1, 7):
        data = study.site.post(task["seed"], task["cases"][f"V{i:02}"]["question"])
        data["temperature"] = 0.0
        if i < 6:
            prefix = slot.parent / f"call-{i:03}"
            prefix.mkdir()
            event = {"role": "target", "request_sha256": digest(data), "reserved_micro_cny": 7000}
            study.write(prefix / "attempt-001.json", event)
            study.write(
                prefix / "meta.json",
                {
                    "role": "target",
                    "request_sha256": digest(data),
                    "input": 50,
                    "output": 10,
                    "model": study.site.MODEL,
                    "cached": 0,
                    "elapsed_ms": 5,
                    "content": "{}",
                },
            )
    attempt = slot / "attempt-001.json"
    study.write(
        attempt, {"role": "target", "request_sha256": digest(data), "reserved_micro_cny": 7000}
    )
    asyncio.run(recovery.recover(tmp_path / "ok"))
    assert not (root / "freeze.json").exists()
    attempt.write_text(
        json.dumps({"role": "target", "request_sha256": "changed", "reserved_micro_cny": 7000})
    )
    with pytest.raises(study.site.StopSearch, match="drift at 6"):
        asyncio.run(recovery.recover(tmp_path / "different"))
