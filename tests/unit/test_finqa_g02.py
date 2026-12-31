import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import finqa_g02 as exp
from packages.benchmark.materials import digest, load
from packages.evaluation.graders import Grader
from packages.optimizers.acceptance import _paired_by_family


def test_frozen_manifest_is_hash_only_and_disjoint():
    manifest = load(exp.MANIFEST)
    assert digest(exp.MANIFEST.read_bytes()) == exp.MANIFEST_SHA
    assert manifest["quotas"] == exp.QUOTAS
    values = manifest["partitions"]
    assert [len(values[p]) for p in exp.QUOTAS] == [24, 12, 60]
    assert len({int(h, 16) for group in values.values() for h in group if len(h) == 64}) == 96
    assert manifest["grader"] == exp.GRADER
    assert manifest["arms"] == exp.ARMS
    assert manifest["search"] == exp.SEARCH and manifest["acceptance"] == exp.ACCEPTANCE
    assert manifest["run_limits"] == exp.RUN_LIMITS
    assert exp.search_settings("C")["optimizer"].pop("selection") == "current_best"
    assert exp.search_settings("D")["optimizer"].pop("selection") == "pareto"


def test_program_and_numeric_contract():
    expr = exp.formula("subtract(5, 3), divide(#0, const_2), multiply(#1, const_m1)")
    assert exp.pilot.arithmetic(expr) == -1
    for bad in ("divide(#0, 2)", "table_sum(a, 0)", "add(1, 2) junk", "add(1, x)"):
        with pytest.raises(ValueError):
            exp.formula(bad)
    grader = Grader(**exp.GRADER)
    assert grader.grade('{"answer": 1.001, "expression":"1"}', "1")[0] == 1
    assert grader.grade('{"answer": 0.00001}', "0")[0] == 1
    for bad in (
        '{"answer":true}',
        '{"answer":"1"}',
        '{"answer":1,"answer":1}',
        "1",
        "[]",
        '{"answer":NaN}',
        '{"answer":1.0011}',
    ):
        assert grader.grade(bad, "1")[0] == 0
    assert Grader(kind="numeric").grade('{"answer":1}', "1")[0] == 0


def test_review_is_frozen_and_does_not_rescore_development(monkeypatch):
    review = load(exp.REVIEW)
    audit = load(exp.DEV_AUDIT)
    assert digest(exp.REVIEW.read_bytes()) == exp.REVIEW_SHA
    assert digest(exp.DEV_AUDIT.read_bytes()) == exp.DEV_AUDIT_SHA
    assert review["manifest_sha256"] == audit["manifest_sha256"] == exp.MANIFEST_SHA
    assert len(audit["results"]) == 24 and sum(r["passed"] for r in audit["results"]) == 16
    excluded = [r for r in audit["results"] if r["id"] in review["excluded_from_search"]]
    assert [r["index"] for r in excluded] == [4, 5, 16, 18, 19, 23]
    assert sum(r["passed"] for r in excluded) == 1
    monkeypatch.setattr(exp, "REVIEW_SHA", "0" * 64)
    with pytest.raises(ValueError, match="review changed"):
        exp.training_review([])


def test_probe_stops_before_search():
    hit = {"passed": True}
    miss = {"passed": False, "expression_passed": False}
    arithmetic = {**miss, "expression_passed": True}
    assert exp.probe_decision([hit] * 23) == "pause_incomplete"
    assert exp.probe_decision([hit] * 22 + [miss] * 2) == "pause_ceiling"
    assert exp.probe_decision([hit] * 21 + [miss, arithmetic, arithmetic]) == "pause_arithmetic"
    assert exp.probe_decision([hit] * 21 + [miss] * 3) == "review_before_search"
    assert exp.probe_decision([hit] * 21 + [{"passed": False}] * 3) == "review_missing_expression"


def test_cluster_interval_preserves_sibling_cases_and_missing_pairs():
    keys = [(i, 1) for i in range(6)]
    old = dict.fromkeys(keys, False)
    new = dict(zip(keys, [True, True, True, False, False, False], strict=True))
    families = ["one"] * 3 + ["two"] * 3
    pair = _paired_by_family(old, new, keys, families, 42)
    assert pair["families"] == 2 and pair["net_pp"] == 50
    assert pair["family_interval_pp"] == [0, 100]
    new[keys[0]] = None
    missing = _paired_by_family(old, new, keys, families, 42)
    assert missing["missing"] == 1 and missing["paired"] == 5
    assert missing["net_pp"] == 40 and missing["family_interval_pp"] is None


def test_probe_is_opt_in_and_only_sends_development(monkeypatch, tmp_path):
    rows = [
        {"id": str(i), "qa": {"question": f"dev-{i}"}, "pre_text": [], "post_text": [], "table": []}
        for i in range(24)
    ]
    monkeypatch.setattr(exp, "verified_selection", lambda: {"train": rows, "locked_test": [None]})
    monkeypatch.setattr(exp, "reference", lambda r: 1.0)
    monkeypatch.setattr(exp.pilot, "credentials", lambda: pytest.fail("unexpected key access"))
    for n in (23, 25):
        with pytest.raises(SystemExit):
            exp.main(
                [
                    "--live-dev",
                    "--confirm-cost",
                    "--max-requests",
                    str(n),
                    "--out",
                    str(tmp_path / "new"),
                ]
            )
    calls = []

    def send(request):
        assert str(request.url) == exp.pilot.ENDPOINT
        assert json.loads(request.content) == exp.pilot.body(rows[len(calls)])
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": '{"answer":1,"expression":"1"}'},
                    }
                ],
                "usage": {"prompt_tokens": 80, "completion_tokens": 12},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(send))
    monkeypatch.setattr(exp.httpx, "Client", lambda **_: client)
    monkeypatch.setattr(exp.pilot, "credentials", lambda: "offline")
    dest = tmp_path / "new"
    args = ["--live-dev", "--confirm-cost", "--max-requests", "24", "--out", str(dest)]
    assert exp.main(args) == 0
    assert load(dest / "summary.json")["decision"] == "pause_ceiling"
    with pytest.raises(SystemExit):
        exp.main(args)
    assert len(calls) == 24


def test_train_file_when_locally_available(monkeypatch):
    # CI intentionally has only the hash manifest, not the 75 MB source file.
    if not exp.pilot.TRAIN.exists():
        return
    monkeypatch.setattr(exp.pilot, "credentials", lambda: pytest.fail("preview read a key"))
    selected = exp.verified_selection()
    firms = {p["id"].split("/")[0] for p in load(exp.pilot.PICKS)}
    reports, questions = set(), set()
    for part, rows in selected.items():
        companies = Counter(r["id"].split("/")[0] for r in rows)
        assert not firms.intersection(companies) and max(companies.values()) <= 3
        firms.update(companies)
        assert Counter(exp.classify(r) for r in rows) == exp.QUOTAS[part]
        reports.update(r["id"].split("/page_")[0] for r in rows)
        questions.update(" ".join(r["qa"]["question"].casefold().split()) for r in rows)
    assert len(reports) == len(questions) == 96
    assert len(exp.development_jobs()) == 24


def test_search_preflight_when_locally_available(monkeypatch, capsys):
    if not exp.pilot.TRAIN.exists():
        return
    pytest.importorskip("gepa")
    monkeypatch.setattr(exp.pilot, "credentials", lambda: pytest.fail("preview read a key"))
    monkeypatch.setattr(exp.httpx, "Client", lambda **kw: pytest.fail("unexpected HTTP client"))
    assert exp.main(["--preflight-search"]) == 0
    output = capsys.readouterr().out
    preview = json.loads(output)
    assert preview["external_requests"] == 0 and preview["maximum_search_requests"] == 570
    assert preview["original_dev"] == 24 and preview["eligible_dev"] == 18
    assert preview["original_misses_in_eligible_dev"] == [10, 12, 17]
    assert preview["locked_not_sent"] == 60 and preview["validation"] == 12
    assert "expected_answer" not in output and "pre_text" not in output
