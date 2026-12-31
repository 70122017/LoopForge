"""Offline verification of the Codex two-body, two-repeat holdout."""

import json
from copy import deepcopy

import pytest

from packages.evaluation.skill_bundle import encode
from scripts import codex_acceptance as pilot
from scripts import codex_acceptance_review as audit


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("live Codex not allowed")

    monkeypatch.setattr(pilot.probe, "answer", fail)


def test_frozen_bodies_and_isolation():
    plan, inputs, jobs = pilot.prepare()
    record = pilot.load(pilot.SOURCE / "report.json")
    old = {t["prompt_sha256"] for t in record["turns"]}
    assert len(jobs) == 64 and plan.repeats == 2 and len(inputs) == 16
    for case in plan.cases:
        assert case.partition == "locked_test"
        assert len([c for c in plan.cases if c.family == case.family]) == 4
    for i, (ident, prompt) in enumerate(jobs):
        key = ident["key"]
        uid, role = key["case"], key["candidate"]
        assert ident["prompt_sha256"] not in old
        family, params = inputs[uid]
        data = json.dumps({"观测参数": params}, ensure_ascii=False, indent=2)
        assert prompt == (
            f"仅根据以下内容作答，不使用工具或读取文件。\n{record[role]}\n"
            f"为{family}生成本次观测执行单。\n{data}\n只返回 JSON。"
        )
        assert inputs[uid][1] in prompt
        assert sum(s in prompt for _, s in inputs.values()) == 1
        assert not any(encode(pilot.expected(s)) in prompt for _, s in inputs.values())
        assert all(
            token not in prompt for token in ["/Users/", "expected", "feedback", "d01", "d08"]
        )
        if i < 32:
            other, other_prompt = jobs[(i ^ 1) + 32]
            assert other_prompt == prompt
            assert other["key"] == {**key, "repeat": 2}
            assert other["contract"] != ident["contract"]


def test_independent_answer_key_from_time_slots():
    _, inputs, _ = pilot.prepare()
    for _, params in inputs.values():
        rain, wind, vis, urgent, duration, cal, wanted = map(int, params.split("/"))
        closed = rain == 1 or wind > 11
        count = 0
        if not closed and (vis >= 5 or urgent):
            for n in range(1, wanted + 1):
                if cal + 10 * n + 5 <= duration:
                    count = n
        assert pilot.expected(params) == {
            "处置": "封闭" if closed else "执行" if count else "暂缓",
            "开顶": count > 0,
            "曝光帧": count,
            "拍摄分钟": count * 10,
        }


@pytest.mark.parametrize("fault", ["family", "params", "old", "missing"])
def test_refuse_repeated_or_incomplete_questions(fault):
    groups = pilot.load(pilot.ARCHIVE / "cases.json")
    name = next(iter(groups))
    if fault == "family":
        groups["凌星计时"] = groups.pop(name)
    elif fault == "params":
        groups[name][0] = groups[name][1]
    elif fault == "old":
        groups[name][0] = pilot.development.prepare().items["d02"].input["观测参数"]
    else:
        groups[name].pop()
    with pytest.raises(ValueError, match="reused family"):
        pilot.cases(groups)


def test_public_replay_cannot_substitute_an_unverified_family():
    groups = pilot.load(pilot.ARCHIVE / "cases.json")
    groups["替代题族"] = groups.pop(next(iter(groups)))
    with pytest.raises(ValueError, match="frozen cases"):
        pilot.cases(groups)


@pytest.fixture(scope="module")
def simulated():
    plan, inputs, jobs = pilot.prepare()
    spec = pilot.manifest(plan, jobs)
    data = {
        "sessions": 64,
        "runtime": spec["runtime"],
        "plan_sha": pilot.fingerprint(spec),
        "turns": [],
        "seconds": 0,
    }
    for ident, _ in jobs:
        k = ident["key"]
        gold = pilot.expected(inputs[k["case"]][1])
        data["turns"].append(
            {
                **ident,
                "answer": encode(gold),
                "status": "completed",
                "usage": {"input_tokens": 50, "output_tokens": 32, "cached_input_tokens": 10},
                "thread_sha256": pilot.fingerprint(k),
            }
        )
    return data


def test_field_loss_on_two_wrong_answers_and_repeat_disagreement(simulated):
    receipts = deepcopy(simulated)
    for row in receipts["turns"]:
        key = row["key"]
        if key["repeat"] == 2:
            continue
        if key["case"] == "n01":
            row["answer"] = '{"开顶":true}' if key["candidate"] == "original" else "{}"
        if key["case"] == "n02" and key["candidate"] == "original":
            row["answer"] = "{}"
    report = audit.assess(receipts)
    assert report["change"]["net"] == 1 and report["change"]["harmed"] == 0
    assert report["scores"]["original"]["passed_once"] == ["n01", "n02"]
    assert report["change"]["critical_losses"] == [{"case": "n01", "repeat": 1, "fields": ["开顶"]}]
    assert report["delivery_risk"]["decision"] == "keep_original"


@pytest.mark.parametrize(
    "fault", ["swapped", "reused", "missing", "changed", "incomplete", "bad_usage", "extra"]
)
def test_reject_bad_receipt(simulated, fault):
    receipts = deepcopy(simulated)
    turns = receipts["turns"]
    if fault == "swapped":
        turns[0], turns[1] = turns[1], turns[0]
    elif fault == "reused":
        turns[4]["thread_sha256"] = turns[0]["thread_sha256"]
    elif fault == "missing":
        turns.pop()
    elif fault == "changed":
        turns[0]["prompt_sha256"] = "other"
    elif fault == "incomplete":
        turns[0]["status"] = "stopped"
    elif fault == "bad_usage":
        turns[0]["usage"]["cached_input_tokens"] = 1000
    else:
        turns.append(turns[-1])
    with pytest.raises(ValueError):
        audit.assess(receipts)


def test_no_reopen_or_changed_plan(tmp_path):
    plan, _, jobs = pilot.prepare()
    with pytest.raises(FileExistsError):
        pilot.run(tmp_path, pilot.fingerprint(pilot.manifest(plan, jobs)))
    with pytest.raises(ValueError, match="unconfirmed"):
        pilot.run(tmp_path / "bad", "different")
    assert not (tmp_path / "bad").exists()


def test_archived_answers_recompute_without_a_provider():
    report = audit.replay()
    assert report["questions"] == 16 and report["repeats"] == 2 and report["sessions"] == 64
    assert len(report["by_case"]) == 16
    for name, score in report["scores"].items():
        counts = [sum(v[name][r] for v in report["by_case"].values()) for r in (0, 1)]
        assert counts == score["correct_by_repeat"]
        assert (
            sum(counts)
            == score["passed"]
            == (2 * len(score["passed_both"]) + len(score["passed_once"]))
        )
    for kind in ("gained", "lost"):
        count = sum(
            len(fields) for v in report["by_case"].values() for fields in v[f"{kind}_fields"]
        )
        assert count == report["change"]["fixed_fields" if kind == "gained" else "harmed_fields"]


def test_archive_rejects_an_edited_answer(monkeypatch):
    load = pilot.load
    source = pilot.ARCHIVE / "receipts.json"
    receipts = load(source)
    # Whitespace preserves the parsed grade, but changes the recorded response.
    receipts["turns"][0]["answer"] += " "
    monkeypatch.setattr(pilot, "load", lambda path: receipts if path == source else load(path))
    with pytest.raises(ValueError, match="saved report"):
        audit.replay()
