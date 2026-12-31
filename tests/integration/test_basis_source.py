"""Keep the synthetic switch checks separate from unchanged DeepSeek receipts."""

import asyncio

import httpx
import pytest

from packages.benchmark import basis_source as audit
from packages.benchmark.materials import load

pytest.importorskip("skillopt")


@pytest.fixture(autouse=True)
def no_http(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("unexpected external request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)


def test_source_changes_the_request_but_is_not_a_write_filter():
    from skillopt.optimizer import skill_aware

    original = dict(skill_aware._RUNTIME)
    runs = audit.probes()
    assert dict(skill_aware._RUNTIME) == original
    normal = runs["failure_notes"]
    assert not normal["calls"]["success"]["asks_notes"]
    assert normal["calls"]["failure"]["asks_notes"]
    assert normal["merge_input"] == ["failure edit", "success edit"]
    assert normal["written"] == ["failure note"]
    assert runs["skip_success"]["body_groups"] == [1, 0]
    assert runs["unexpected_field"]["calls"] == normal["calls"]
    assert runs["unexpected_field"]["written"] == ["failure note", "success note"]
    assert runs["reuse_directory"]["calls"] == {}
    assert runs["reuse_directory"]["written"] == runs["both"]["written"]


def test_unmodified_print_requests_and_selected_clauses():
    report = asyncio.run(audit.diagnose())
    assert report == load(audit.REPORT)
    plain, basis = (report["print"][k] for k in ("plain", "basis"))
    assert plain["replayed"] + basis["replayed"] == 873
    assert plain["messages"][2]["issue"]["code"] == "invalid_json"
    assert plain["ranking"]["selected_indices"] == [0, 2]
    assert [x["case_id"] for x in plain["lost"]] == [3, 4, 11, 14, 21, 23]
    assert plain["validation"] == [1, 4]
    first, second, third, success, failed, final = basis["messages"]
    assert [r["evidence_count"] for r in (first, second, third, success)] == [8, 8, 3, 0]
    assert [
        sum("复核" in f for f in r["wrong_fields"].values()) for r in (first, second, third)
    ] == [5, 2, 1]
    assert "复核" not in second["wrong_fields"]["D09"]
    assert "复核" not in third["wrong_fields"]["D12"]
    assert [[v["support_count"] for v in item["edits"]] for item in failed["inputs"]] == [
        [8] * 3,
        [8] * 3,
        [3] * 3,
    ]
    assert failed["review_edits"] == final["review_edits"]
    assert "撤单或等签场景复核=false" in second["review_edits"][0]["content"]
    assert "撤单或等签场景复核=false" in final["review_edits"][0]["content"]
    assert basis["applied_rule_index"] == 3 and basis["ranking"]["mode"] == "not_required"
    assert basis["lr"]["learning_rate"] == basis["lr"]["available_update_items"] == 4
    assert basis["validation"] == [1, 9]
    assert [x["case_id"] for x in basis["lost"]] == [3, 4, 9, 12, 21, 23]
