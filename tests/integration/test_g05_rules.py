import json
from unittest.mock import AsyncMock

import pytest

from packages.benchmark import g05_rules as bench
from packages.benchmark import g05_venue_audit
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import IncompleteRun
from packages.optimizers.instruction_rules import RuleEvolution


def engine(index=0, **overrides):
    f = bench.read_suite().tasks[index]
    task, space, dev, _ = bench.material(f)
    args = {
        "vocabulary": space,
        "extract": bench.extract,
        "strategy": "C",
        "target": bench.LocalTarget(task),
        "proposer": bench.LocalEditor(),
        "max_calls": 82,
        "max_tokens": 500_000,
    }
    return RuleEvolution(task, dev, **(args | overrides))


def test_real_archive_regrade_and_hand_projection_have_distinct_scopes():
    audit = g05_venue_audit.audit()
    assert audit["new_model_answers"] == 0
    for row in audit["observed"].values():
        assert row["entry_clause_before_repair"]
        assert [r["id"] for r in row["regressions"]] == ["E04", "X03", "X05"]
    assert audit["observed"]["A2"]["claim_repair_first"]
    first, second, both = audit["development"]["trials"]
    assert first["lost"] == ["D02"] and second["lost"] == ["D05"]
    assert both["fixed"] == ["D01", "D07"] and both["other_branches"] == ["D08", "D10"]
    assert both["reason"] == "selected" and both["lost"] == []


@pytest.mark.asyncio
async def test_paired_same_failure_equal_analysis_inputs_and_separate_costs():
    run = engine()
    run.target.chat = AsyncMock(wraps=run.target.chat)
    report = await run.paired()
    shared, b, b2, c = report["attempts"]
    assert shared["reason"] == "regression"
    assert b["messages"][1] == b2["analysis"]["messages"][1] == c["analysis"]["messages"][1]
    for event in (b, b2, c):
        assert event["parent"] == report["original"]
        packet = json.loads(event["messages"][1]["content"])
        assert packet["last_rejection"]["failed_hash"] == shared["candidate"]
    a = report["arms"]
    assert [a[k]["editor_calls"] for k in bench.STRATEGIES] == [1, 2, 2]
    assert [a[k]["standalone_calls"] for k in bench.STRATEGIES] == [13, 14, 14]
    assert a["C"]["physical_calls"] == 2 and a["C"]["standalone_tokens"] > a["C"]["physical_tokens"]
    assert report["calls"] == len(report["receipts"]) == 42
    assert all(arm["complete_repair"] for arm in a.values())
    for call in run.target.chat.await_args_list:
        system, user = call.args[0]
        assert set(json.loads(user["content"])) == set(run.vocabulary["facts"]) | {"count"}
        assert system["content"] in {v["text"] for v in report["versions"].values()}
        assert "evidence_ids" not in system["content"]
    with pytest.raises(RuntimeError):
        await run.run()


@pytest.mark.asyncio
async def test_measured_gain_vs_independent_control_is_not_implied_by_lineage():
    report = await bench.run_suite()
    first, second, full = report["tasks"]
    assert report["external_requests"] == 0 and not report["independent_acceptance"]
    summary = bench.brief(report)
    assert summary["totals"]["paired"] == 2
    assert summary["totals"]["complete_repairs"] == {"B": 1, "B2": 2, "C": 1}
    assert summary["totals"]["net_regression_wins_over_R3"] == {"B": 0, "B2": 0, "C": 0}
    assert summary["tasks"][1]["paired_regression"] == {"parent": 6, "B": 6, "B2": 9, "C": 8}
    assert summary["tasks"][2]["paired_regression"] is None
    assert first["runs"]["C"]["outcome"] == "late_from_original"
    run = second["runs"]["C"]
    assert run["outcome"] == "cumulative"
    assert run["regression"]["correct"] == {"P0": 6, "E1": 8, "R3": 9, "E3": 9}
    assert run["regression"]["comparisons"]["E3-R3"]["fixed"] == []
    c1, r2, e2, r3, e3 = run["attempts"]
    assert r2["parent"] == r3["parent"] == c1["parent"]
    assert c1["retained"] == e2["parent"] == e3["parent"] != r3["parent"]
    assert e2["reason"] == "no_supported_rule"
    assert all(v["text"].startswith("---\nname: review\n---") for v in run["versions"].values())
    assert full["pair"]["status"] == "not_triggered" and not full["pair"]["arms"]
    assert all(not r["attempts"] and r["calls"] == 4 for r in full["runs"].values())


@pytest.mark.asyncio
async def test_changes_to_public_regression_labels_never_steer_development():
    f = bench.read_suite().tasks[0]
    original = await bench.run_fixture(f)
    f.regression[0] = (f.regression[0][0], f.regression[0][1], "关闭")
    modified = await bench.run_fixture(f)
    assert original["pair"]["arms"] == modified["pair"]["arms"]
    assert original["pair"]["regression"] != modified["pair"]["regression"]
    for k in bench.STRATEGIES:
        for part in ("versions", "attempts", "results"):
            assert digest(original["runs"][k][part]) == digest(modified["runs"][k][part])
        assert original["runs"][k]["regression"] != modified["runs"][k]["regression"]
    f.regression[0] = (f.dev[0][0], f.regression[0][1], "关闭")
    with pytest.raises(ValueError, match="来源重叠"):
        bench.material(f)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["omitted", "misexecuted"])
async def test_projection_never_overrides_real_execution_or_existing_priority(failure):
    run = engine()
    original = run.proposer.chat
    target = run.target.chat

    async def editor(messages, **kwargs):
        reply = await original(messages, **kwargs)
        if failure == "omitted" and kwargs["tag"] == "g05_edit":
            patch = json.loads(reply.content)
            patch["replace"] = patch["replace"].replace("币种=外币且", "")
            reply.content = canonical(patch)
        return reply

    async def answer(messages, **kwargs):
        reply = await target(messages, **kwargs)
        if failure == "misexecuted" and "则外汇岗" in messages[0]["content"]:
            data = json.loads(reply.content)
            if data["route"] == "关闭":
                reply.content = canonical({**data, "route": "外汇岗"})
        return reply

    run.proposer.chat = editor
    run.target.chat = answer
    report = await run.run()
    e2 = next(e for e in report["attempts"] if e["slot"] == "E2")
    assert e2["reason"] == "regression" and e2["retained"] == report["versions"]["P0"]["hash"]
    check = e2["projection_check"][0]
    assert check["predicted"] == check["executed"]
    if failure == "omitted":
        assert check["missing_literals"] == ["外币"]
    else:
        assert check["missing_literals"] == [] and check["other_branch_losses"] == ["D06"]


@pytest.mark.asyncio
async def test_invalid_analysis_cannot_buy_extra_calls_or_write_a_patch():
    run = engine()

    async def invalid(messages, **kwargs):
        assert kwargs["tag"] == "g05_analyze"
        return bench.simulated_reply(messages, '{"rules":[],"rules":[]}')

    run.proposer.chat = invalid
    report = await run.run()
    assert report["outcome"] == "unchanged" and report["calls"] == 17
    assert all(a["reason"] == "invalid_analysis" for a in report["attempts"])
    with pytest.raises(IncompleteRun):
        await engine(max_calls=13).run()


def test_replay_checks_actual_trace_and_blocks_overwrite(tmp_path):
    path = tmp_path / "run"
    bench.main(["--out", str(path)])
    bench.main(["--verify", str(path)])
    with pytest.raises(FileExistsError):
        bench.main(["--out", str(path)])
    trace = load(path / "trace.json")
    trace["tasks"][0]["runs"]["C"]["outcome"] = "fabricated"
    (path / "trace.json").write_text(canonical(trace))
    with pytest.raises(SystemExit):
        bench.main(["--verify", str(path)])
