"""No-network regressions for the public intent comparison."""

import asyncio
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import banking77 as study

pytestmark = pytest.mark.skipif(
    not all((study.SOURCE / name).is_file() for name in study.FILES),
    reason="requires local PolyAI CSVs",
)


def test_no_cross_split_reuse():
    spec = study.plan()
    cases = spec["tasks"]["banking"]["cases"]
    assert len({row["family_id"] for row in cases.values()}) == 202
    assert (
        len(
            {
                ("test" if i.startswith("T") else "train", row["source_row"])
                for i, row in cases.items()
            }
        )
        == 202
    )
    assert {p: sum(i.startswith(p) for i in cases) for p in "DVT"} == {"D": 24, "V": 24, "T": 154}
    tests = Counter(
        json.loads(row["expected_answer"])["intent"]
        for i, row in cases.items()
        if i.startswith("T")
    )
    assert len(tests) == 77 and set(tests.values()) == {2}
    assert spec["max_calls"] == 2 * spec["train_cap"][0] + spec["test_cap"][0]
    assert spec["max_micro"] == 2 * spec["train_cap"][1] + spec["test_cap"][1]
    assert study.digest(spec) == "86bdfddb2a29dd5c528c9a2c28b4cbd1512990ef00fa0e8228292743b26d4348"


@pytest.mark.skipif(not study.runtime.ARCHIVE.is_file(), reason="requires pinned upstream source")
def test_banking77(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    root = tmp_path / "mock"
    spec = study.plan()
    cases = spec["tasks"]["banking"]["cases"]
    simulate = study.Meter.simulate

    def checked(m, request, idx):
        if idx and idx.startswith("T"):
            assert (root / "freeze.json").is_file()
            assert len(list(root.glob("banking/*/search.json"))) == 2
        if not idx:
            assert all(
                c["question"] not in request.content.decode()
                for i, c in cases.items()
                if not i.startswith("D")
            )
        return simulate(m, request, idx)

    async def deny(*a, **kw):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    monkeypatch.setattr(study.Meter, "simulate", checked)
    asyncio.run(study.execute(root, spec))
    result = study.export(root, tmp_path / "report")
    assert result["total"]["requests"] == result["total"]["logical"] - 48
    assert [result["cohorts"][n]["size"] for n in ("all", "focus", "other")] == [154, 48, 106]
    for a in ("A", "B"):
        assert len(result["training"][a]["steps"]) == 4
    monkeypatch.setattr(study, "SOURCE", tmp_path / "no-download")
    assert study.verify(tmp_path / "report") == result
    record = study.audit.collect(root, study.ARMS)
    record["results"]["banking"]["A"]["receipts"][0]["content"] = "tampered"
    with pytest.raises(study.SITE.StopSearch, match="baseline drift"):
        study.assess(record)
