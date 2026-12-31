"""Rehearsal data only. Never load the one-use independent questions."""

from pathlib import Path

import pytest

from apps.api.app.iteration_offline import request_body
from packages.evaluation.skill_bundle import Bundle, encode, lines, parse
from scripts.contract_amendments import PACK, audit, decide, rehearsal, seal


@pytest.fixture
def pack(tmp_path, monkeypatch):
    # Permit reading visible source files only, including on a clean checkout.
    original = Path.open

    def guarded(self, *args, **kwargs):
        if self.resolve() == (PACK / "dataset.jsonl").resolve():
            pytest.fail("sealed inputs must stay closed")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    target = tmp_path / "rehearsal"
    rehearsal(target)
    return target


def test_policy_is_derivable_at_model_boundary(pack):
    summary = audit(pack)
    assert summary["cases"] == {"train": 8, "validation": 6, "locked_test": 12}
    assert summary["contrast_pairs"] == 13
    bundle = Bundle(pack)
    assert bundle.config.grader == "strict_json"
    spec = parse((pack / "iteration.json").read_text())
    assert [(a["engine"], a["progress_feedback"]) for a in spec["arms"]] == [
        ("direct", True),
        ("skillopt", False),
        ("skillopt", True),
    ]
    body = bundle.skill.split("\n---\n")[1].strip()
    for uid, item in bundle.items.items():
        request = request_body(bundle, "skill", body, uid)
        question = request["messages"][-1]["content"]
        assert request["messages"][0]["content"] == body
        assert parse(question[question.index("{") :]) == item.input
        assert item.family not in question and bundle.reference(item) not in question
        assert set(spec["critical"]) <= item.expected.keys()
        assert set(item.expected).issubset({key for key in item.expected if key in body})
        assert item.expected["规则编号"] in body
        assert decide(item.input) == item.expected


@pytest.mark.parametrize(
    "change,rule",
    [
        ({}, "R7"),
        ({"本次变更额": 4999}, "R8"),
        ({"本次变更额": 5000}, "R8"),
        ({"本次变更额": 10000}, "R7"),
        ({"本次变更额": 10001}, "R3"),
        ({"原合同额": 100001, "本次变更额": 10000}, "R7"),
        ({"原合同额": 99999, "本次变更额": 10000}, "R3"),
        ({"事由": "抢修", "应急授权有效": True, "本次变更额": 10000}, "R6"),
        ({"事由": "抢修", "应急授权有效": True, "本次变更额": 10001, "历史净增额": -1}, "R5"),
        ({"事由": "换规格", "本次变更额": -10001}, "R4"),
        ({"事由": "换规格", "本次变更额": 10001, "历史净增额": -2}, "R4"),
        ({"事由": "换规格", "历史净增额": 8000}, "R3"),
        ({"操作": "补正重提", "历史净增额": 8000}, "R2"),
        ({"操作": "补正重提", "基础材料齐全": False}, "R1"),
        ({"操作": "撤销", "基础材料齐全": False, "历史净增额": 9000}, "R0"),
    ],
)
def test_priority_and_neighbors(change, rule):
    request = {
        "操作": "提交",
        "事由": "调价",
        "原合同额": 100000,
        "历史净增额": 0,
        "本次变更额": 5001,
        "经办权限": 5000,
        "基础材料齐全": True,
        "补正说明齐全": False,
        "应急授权有效": False,
        **change,
    }
    result = decide(request)
    assert result["规则编号"] == rule
    assert result["拟累计净增额"] == request["本次变更额"] + request["历史净增额"]


@pytest.mark.parametrize(
    "damage",
    [
        "gold",
        "missing",
        "extraneous",
        "input_type",
        "output_type",
        "duplicate",
        "nonminimal",
        "same_family",
        "schema",
    ],
)
def test_reject_invalid_business_evidence(pack, damage):
    data = pack / "dataset.jsonl"
    rows = list(lines(data))
    x = rows[0]
    if damage == "gold":
        x["expected"]["审批层级"] = "外部审批"
    elif damage == "missing":
        del x["input"]["经办权限"]
    elif damage == "extraneous":
        x["input"]["标准答案"] = x["expected"]
    elif damage == "input_type":
        x["input"]["本次变更额"] = False
    elif damage == "output_type":
        x["expected"]["是否重新签批"] = int(x["expected"]["是否重新签批"])
    elif damage == "duplicate":
        rows[-1]["input"] = x["input"]
        rows[-1]["expected"] = x["expected"]
    elif damage == "nonminimal":
        x["input"]["原合同额"] += 1
        x["input"]["经办权限"] += 3
        x["expected"] = decide(x["input"])
    elif damage == "same_family":
        rows[-1]["family"] = x["family"]
    elif damage == "schema":
        del x["expected"]["依据字段"]
    data.write_text("".join(encode(row) + "\n" for row in rows))
    with pytest.raises(ValueError):
        audit(pack)


def test_seal_cannot_be_reopened_or_overwritten(pack, monkeypatch):
    summary = seal(pack)
    assert summary == parse((pack / "seal.json").read_text())
    original = Path.open

    def guarded(self, *args, **kwargs):
        if self == pack / "dataset.jsonl":
            pytest.fail("the second invocation must not touch the archive")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    for fn in (audit, seal):
        with pytest.raises(ValueError, match="sealed"):
            fn(pack)


def test_inconsistent_written_policy_rejected(pack):
    policy = pack / "SKILL.md"
    policy.write_text(
        policy.read_text().replace("| R7 | 待复签 | 采购经理 |", "| R7 | 待复签 | 采购总监 |")
    )
    with pytest.raises(ValueError, match="制度"):
        audit(pack)


def test_exercise_contains_no_formal_test_family(pack):
    families = parse((PACK / "iteration.json").read_text())["families"]
    held = {f for f, g in families.items() if g == "locked_test"}
    assert not {x.family for x in Bundle(pack).items.values()}.intersection(held)


@pytest.mark.parametrize(("changing", "markers"), [(False, False), (True, False), (True, True)])
def test_rehearsal_all_arms_end_to_end(pack, monkeypatch, changing, markers):
    """Exercise both an unchanged oracle and a validation win with delivery harm."""
    import asyncio
    import socket
    import subprocess

    from scripts import codex_iteration, codex_probe
    from tests.integration.test_evaluation_iteration import isolated

    def forbidden(*args, **kwargs):
        pytest.fail("no subscription or network access")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(codex_probe, "answer", forbidden)
    monkeypatch.setattr(subprocess, "Popen", isolated)

    # A separate disposable control lets us observe the exact first draft on
    # development when the trainer would otherwise insert an empty placeholder.
    placeholder = "\n\n<!-- SLOW_UPDATE_START -->\n<!-- SLOW_UPDATE_END -->"
    if markers:
        path = pack / "SKILL.md"
        path.write_text(path.read_text().rstrip() + placeholder + "\n")
    body = Bundle(pack).skill.split("\n---\n")[1].strip()
    headings = ["## 金额与授权"] + [f"## 复核金额与授权（{k}）" for k in range(1, 5)]
    # Test-only faults by rule, independent of case IDs, arm, partition and labels.
    # R6 is repaired, lost, then recovered. R3 is damaged from step two onward.
    supported = ["01235", "012356", "012456", "0124578", "01245678"]
    turns = []

    def invoke(ticket, prompt):
        turns.append(ticket)
        stage = ticket["stage"]
        if ticket["case"]:
            response = decide(parse(prompt[prompt.index("{") :]))
            if changing:
                (version,) = [i for i, h in enumerate(headings) if h in prompt.splitlines()]
                if response["规则编号"][1] not in supported[version]:
                    response["审批层级"] = (
                        "采购总监" if response["审批层级"] != "采购总监" else "采购经理"
                    )
        elif changing and stage in ("analyst", "merge", "direct"):
            k = ticket["round"]
            patch = {
                "edits": [{"op": "replace", "target": headings[k - 1], "content": headings[k]}]
            }
            if stage == "direct":
                response = {
                    "prompt": body.replace(headings[0], headings[k]),
                    "reasoning": "复核权限",
                }
            elif stage == "analyst":
                reason = "检查成功" if "Successful Trajectories" in prompt else "检查失败"
                response = {"patch": {**patch, "reasoning": reason}}
            else:
                response = patch
        elif stage == "direct":
            response = {"reasoning": "沿用制度", "prompt": body}
        elif stage == "analyst":
            response = {"patch": {"reasoning": "沿用制度", "edits": []}}
        elif stage == "merge":
            response = {"edits": []}
        elif stage in ("meta_skill", "slow_update"):
            response = {stage + "_content": "核对带符号金额。"}
        else:
            pytest.fail(f"unexpected call {stage}")
        return (
            str(ticket["n"]),
            {"input_tokens": 9, "cached_input_tokens": 1, "output_tokens": 3},
            encode(response),
        )

    preview = asyncio.run(codex_iteration.run(pack, invoke=invoke))
    assert not turns
    output = pack.parent / "run"
    report = asyncio.run(codex_iteration.run(pack, output, preview["seal"], invoke=invoke))
    assert report["external_calls"] == 0
    assert set(report["targets"]) == {"skill"}
    scores = report["targets"]["skill"]["scores"]
    assert set(scores) == {"direct", "skillopt_off", "skillopt_on"}
    assert report["sessions"]["completed"] == len(turns)
    for reuse in parse((output / "shared.json").read_text()):
        original = turns[reuse["source"] - 1]
        assert all(
            original[f] == reuse[f]
            for f in ("stage", "request_sha", "prompt_sha256", "case", "body_sha", "repeat")
        )
    if changing:
        training = parse((output / "training.json").read_text())["skill"]
        for name, row in scores.items():
            assert row["all_repeats_correct"] == {
                "original": 6,
                "first": 8,
                "second": 7,
                "final": 10,
            }
            assert row["vs_final"]["original"]["net"] == 4
            assert len(row["vs_final"]["original"]["critical_losses"]) == 2
            assert row["after_second"] == 3
            assert sum(training[name]["steps"][-1]["validation"].values()) == 6
            assert row["decision"] == "keep_original"
        off, on = training["skillopt_off"], training["skillopt_on"]
        assert on["meter"]["prefix"]["fork"]["round"] == 2
        assert [s["development_progress"] for s in on["steps"]] == [
            s["development_progress"] for s in off["steps"]
        ]

        def last_reflection(run):
            return str(
                [e["messages"] for e in run["edits"] if e["stage"] == "analyst" and e["round"] == 4]
            )

        progress = on["steps"][-1]["development_progress"]
        assert '"critical_losses": ["审批层级"]' in last_reflection(on)
        assert '"critical_losses": ["审批层级"]' not in last_reflection(off)
        assert any(c.get("vs_previous", {}).get("harmed") for c in progress["by_case"].values())
        if markers:
            assert progress["first_repair_status"] == "measured"
            assert '"first_repair_relapsed": true' in last_reflection(on)
        else:
            parent = on["steps"][1]["parent"]
            assert on["versions"][parent] == on["versions"]["1"] + placeholder + "\n"
            assert progress["first_repair_status"] == "no_paired_ordinary_rollouts"
            assert '"first_repair_relapsed": true' not in last_reflection(on)
            assert any(
                r.get("first_repair_relapsed")
                for r in training["direct"]["steps"][-1]["development_progress"]["by_case"].values()
            )
        assert '"first_repair_relapsed": true' not in last_reflection(off)
        return
    for row in scores.values():
        assert row["all_repeats_correct"]["original"] == 12
        assert row["all_repeats_correct"]["final"] == 12
        assert row["vs_final"]["original"]["net"] == 0
