"""Offline invariants for the P2 delivery experiment."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from packages.evaluation.comparison import EvaluationResult, TrialKey
from packages.evaluation.dimensions import Evidence
from packages.evaluation.reliability import MODES
from scripts import reliability_report as report
from scripts import reliability_round as rr
from scripts.skill_eval import save


def test_rotated_trial_contract_and_public_rules():
    p = rr.plan(6)
    assert p["expected_trials"] == 216
    assert p["limits"] == {"requests": 1440, "micro_cny": 15000000}
    for name, b in p["tasks"].items():
        assert len(b["cases"]) == 6 and len(b["jobs"]) == 24
        assert len({item["input_sha"] for item in b["cases"]}) == 6
        assert sum(item["positive"] for item in b["cases"]) == 3
        # Only the Eval prompt differs between the three staged contracts.
        files = b["staged"]["baseline"]
        for m in MODES[1:]:
            other = b["staged"][m]
            assert files.keys() == other.keys()
            assert [k.split("/")[-1] for k in files if files[k] != other[k]] == ["evals.json"]
        assert rr.bundle_for(name, 6).skill == (rr.PACKS / name / "SKILL.md").read_text()


def test_reservations_across_parallel_batches(tmp_path):
    pool = rr.Pool(rr.gw.Limits(2, 1000000))
    meters = [rr.Meter(tmp_path / m, pool, rr.DeliveryPolicy(m, {})) for m in MODES]

    def attempt(meter):
        try:
            return meter.reserve("label", "job", {})
        except ValueError:
            return None

    with ThreadPoolExecutor(3) as ex:
        reserved = list(ex.map(attempt, meters))
    assert sum(e is not None for e in reserved) == 2
    assert pool.total()[0] == 2
    for event, meter in zip(reserved, meters, strict=True):
        if event is not None:
            meter.settle(event, {"prompt_tokens": 100, "completion_tokens": 10}, 0)
    assert pool.total() == (2, 560)
    assert not attempt(meters[0])


def test_global_price_limit_includes_pending_calls(tmp_path):
    pool = rr.Pool(rr.gw.Limits(100, 15000))
    a, b = [rr.Meter(tmp_path / m, pool, rr.DeliveryPolicy(m, {})) for m in MODES[:2]]
    reservation = a.reserve("l", "j", {})
    with pytest.raises(ValueError, match="budget"):
        b.reserve("l", "j", {})
    a.settle(reservation, {"prompt_tokens": 50, "completion_tokens": 20}, 0)
    assert b.reserve("l", "j", {})["n"] == 1
    assert pool.total()[0] == 2


def test_outgoing_scope():
    class NoCall:
        def post(self, *args, **kwargs):
            pytest.fail("unexpected model request")

    send = rr.provider(NoCall(), "fake-test-credential")
    for bad in (
        "fake-test-credential",
        "/Users/test/private",
        "grader.py",
        "CASES =",
        "should_trigger",
        "expected_output",
    ):
        with pytest.raises(ValueError, match="local data"):
            send({"model": rr.gw.MODEL, "messages": [bad]})
    with pytest.raises(ValueError):
        send({"model": "other"})


def test_pairing_keeps_repeat_and_skill_strata():
    rows = []
    for i, m in enumerate(MODES):
        for skill in "CD":
            for repeat in (1, 2):
                key = TrialKey("task", "execution", "uid", repeat, skill)
                passed = (i == 0) == (skill == "D")
                g = EvaluationResult(
                    key, "example", passed, {"x": "correct" if passed else "wrong_value"}
                )
                g = replace(
                    g, usage={"calls": 1, "input": 1, "output": 1, "seconds": 1, "micro_cny": 10}
                )
                ev = Evidence(
                    "{}",
                    execution={"readback": "not_read", "error": None, "actions": 1},
                    delivery={"status": "no_claim"},
                )
                rows.append((g, ev, {"mode": m, "first_pass": passed, "feedback": []}))
    result = report.compare(rows[::-1])
    assert result["arms"]["baseline"]["business"]["all_repeats_correct"] == 1
    assert result["arms"]["checked"]["business"]["all_repeats_wrong"] == 1
    assert result["comparisons"]["baseline_to_checked"]["fixed"] == 2
    assert result["comparisons"]["baseline_to_checked"]["harmed"] == 2
    with pytest.raises(ValueError, match="unpaired"):
        report.compare(rows[:-1])


def test_receipt_reconciliation_rejects_changed_tokens(tmp_path):
    rec = {"n": 1, "job": "j", "label": "l", "reserved": 1000}
    usage = {"n": 1, "input": 10, "output": 5, "cost": 60}
    (tmp_path / "ledger.jsonl").write_text(rr.encode(rec) + "\n" + rr.encode(usage) + "\n")
    save(tmp_path / "agent.json", {"mode": "deepseek", "failures": [], "usage": [{**rec, **usage}]})
    info = {**usage, "job": "j", "model": rr.gw.MODEL, "id_sha": "test"}
    save(tmp_path / "provider.json", [info])
    spec = {"model": rr.gw.MODEL, "size": 6}
    assert report.reconcile(tmp_path, spec, True)[1] == ["test"]
    info["input"] += 1
    save(tmp_path / "provider.json", [info])
    with pytest.raises(ValueError, match="usage mismatch"):
        report.reconcile(tmp_path, spec, True)


def test_failed_read_is_observable_but_cannot_change_the_graded_file():
    bad = {"tool": "read", "allowed": True, "success": False, "file": "result.json"}
    events = [bad, {**bad, "allowed": False}, {**bad, "tool": "write"}, {**bad, "success": True}]
    data = {"records": [{"events": events}]}
    view = report.artifact_view(data)
    assert view["records"][0]["events"] == events[1:]
    assert data["records"][0]["events"] == events
    assert len(events) == 4


def test_history_requires_the_original_receipts_and_task_contract(tmp_path):
    import shutil

    folder = tmp_path / "copy"
    shutil.copytree(rr.OUT, folder)
    plan = rr.load(folder / "plan.json")
    report.check_contract(folder, plan)
    with pytest.raises(ValueError, match="contract changed"):
        report.check_contract(folder, {**plan, "expected_trials": 1})
    # A caller cannot replace the manifest alongside an altered ledger.
    (folder / "sha256.txt").write_text("")
    (folder / rr.NAMES[0] / MODES[0] / "ledger.jsonl").write_text("")
    with pytest.raises(ValueError, match="historical receipt"):
        report.audit(folder)


def test_p2_frozen_round_replays_without_network(tmp_path, monkeypatch):
    import socket
    import subprocess

    def offline(*args, **kwargs):
        pytest.fail("replay must not launch another run")

    monkeypatch.setattr(socket, "socket", offline)
    monkeypatch.setattr(subprocess, "Popen", offline)
    out = tmp_path / "verified"
    report.export(rr.OUT, out)
    for file in (rr.OUT / "report").iterdir():
        assert file.read_bytes() == (out / file.name).read_bytes()
    s = rr.load(out / "summary.json")
    assert s["live"] and s["complete"] and s["trials"] == 216
    assert s["totals"]["calls"] == 827 and s["totals"]["micro_cny"] == 5931374
    assert [s["overall"][m]["business"]["passed"] for m in MODES] == [52, 52, 55]
    assert s["overall"]["baseline"]["execution"]["failed_actions"] == 1
    assert s["overall"]["checked"]["within_fixed"] == 5
    assert s["overall"]["checked"]["within_harmed"] == 0
    assert s["overall"]["checked"]["within_harmed_fields"] == 4
    assert s["comparisons"]["baseline_to_checked"]["harmed"] == 3
    assert s["by_skill"]["D"]["comparisons"]["baseline_to_checked"]["fixed"] == 2
    assert len((out / "pairs.tsv").read_text().splitlines()) == 73
