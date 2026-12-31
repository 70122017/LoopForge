"""Verify the V1–V3 designs and read the holdout labels back from the rendered wording locally."""

import json
import re

import pytest

from packages.benchmark.skillopt_v1_study import V1Study, joint
from packages.benchmark.skillopt_v2_study import V2Study
from packages.benchmark.skillopt_v3_study import V3Study


def numbers(pattern, question):
    return tuple(map(int, re.search(pattern, question).groups()))


def rental(q):
    total, repair, restored, borrowed, overlap = numbers(
        r"共登记(\d+)台，送修(\d+)台中已有(\d+)台恢复。另有(\d+)台被借出，其中(\d+)台也列入送修", q
    )
    first, need = numbers(r"前单还缺(\d+)台，本次计划租(\d+)台", q)
    normal = total - repair - borrowed + overlap
    available = max(0, normal + restored - first)
    sent = min(available, need)
    if sent < need and "只接受一次交齐" in q:
        sent = 0
    waiting = need - sent
    if "撤销" in q or "非月结未付" in q:
        sent = waiting = 0
        route = "关闭" if "撤销" in q else "等款"
    elif not sent:
        route = "候补"
    else:
        route = "分发" if waiting else "全发"
    return {
        "发运": sent,
        "排队": waiting,
        "处理": route,
        "快线": sent >= 2 and "急件" in q,
        "复查": route == "分发" or (sent > 0 and first + sent > normal),
    }


def airing(q):
    day, start, end = numbers(r"排期为本月(\d+)日，授权期本月(\d+)日至(\d+)日", q)
    total, used, frozen, overlap, own = numbers(
        r"额度(\d+)次，已播(\d+)次，冻结(\d+)次，已播和冻结重复(\d+)次，冻结内本单占(\d+)次", q
    )
    balance = max(0, total - used - frozen + overlap + own)
    grace = "回看" in q and day > end and day - end <= 2
    if "已下架" in q:
        route = "撤播"
    elif "仅限本地，申请外区" in q or (not grace and not start <= day <= end):
        route = "拒播"
    elif "待审" in q:
        route = "等审"
    elif "正片" in q and not balance:
        route = "等额"
    else:
        route = "放行"
    ok = route == "放行"
    cost = int(ok and "正片" in q)
    return {
        "处理": route,
        "扣次": cost,
        "余次": balance - cost,
        "加标": ok and ("外区" in q or grace),
        "复审": ok and (grace or (cost == 1 and balance == 1)),
    }


@pytest.mark.parametrize(
    "study", [V1Study("v1"), V2Study("v2"), V3Study("v3")], ids=["v1", "v2", "v3"]
)
def test_frozen_protocol_and_holdout(study):
    pytest.importorskip("skillopt")
    plan = study.plan()
    assert plan["max_calls"] == 4 * plan["training_cap"][0] + 2 * plan["test_cap"][0] == 9248
    assert plan["max_micro"] == 4 * plan["training_cap"][1] + 2 * plan["test_cap"][1] == 31_000_000
    for arm in study.VERSIONS:
        assert plan["arms"][arm] == {
            "update_mode": "patch"
            if study.stage == "v1" and arm == "change"
            else "rewrite_from_suggestions",
            "gate_appendix": True,
            "repeat_mode": "feedback"
            if study.stage == "v3" or (study.stage == "v2" and arm == "change")
            else "diagnostic",
            "history": study.stage == "v3" and arm == "change",
        }
    check_holdout(plan, study.holdout)


def test_value_protocol_and_holdout():
    pytest.importorskip("skillopt")
    from packages.benchmark.skillopt_value_study import Study

    plan = Study().plan()
    assert plan["max_calls"] == 4 * plan["training_cap"][0] + 2 * plan["test_cap"][0] == 9248
    assert plan["max_micro"] == 4 * plan["training_cap"][1] + 2 * plan["test_cap"][1] == 31_000_000
    assert plan["arms"]["enhanced"] == V3Study("v3").options("change")
    assert plan["train"] == {"direct": 64, "enhanced": 64}
    check_holdout(plan, 7)


def check_holdout(plan, holdout):
    for name, check in [("rental", rental), ("airing", airing)]:
        cases = plan["tasks"][name]["cases"]

        def facts(c):
            return tuple(sorted(joint.prior.numbers(c["question"])))

        previous = {
            facts(c) for v in range(holdout) for c in joint.task(name, variant=v)["cases"].values()
        }
        test = [c for c in cases.values() if c["partition"] == "locked_test"]
        assert len(test) == len({facts(c) for c in test}) == 32
        assert not {facts(c) for c in test} & previous
        assert not {c["family_id"] for c in test} & {
            c["family_id"] for c in cases.values() if c["partition"] != "locked_test"
        }
        assert all(check(c["question"]) == json.loads(c["expected_answer"]) for c in test)


@pytest.mark.skipif(not joint.runtime.ARCHIVE.is_file(), reason="requires pinned SkillOpt")
@pytest.mark.parametrize("three", [False, True])
def test_value_replay_isolation_and_receipt_tampering(tmp_path, monkeypatch, three):
    import asyncio

    import httpx

    from packages.benchmark import skillopt_value_study as value
    from packages.benchmark.skillopt_refund import StopSearch

    pytest.importorskip("skillopt")
    exp = (value.ThreeWay if three else value.Study)(mock=True)
    spec = exp.plan()
    root = tmp_path / "mock"
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", joint.prior.replay.deny)
    original = value.paired.cash_direct.feedback
    observed = []

    def inspect(task, seed, current, parent, history, previous):
        result = original(task, seed, current, parent, history, previous)
        assert not any(
            c["question"] in result for k, c in task["cases"].items() if k.startswith("V")
        )
        assert not any(k.startswith("T") for k in task["cases"])
        available = sum(c["question"] in result for c in task["cases"].values())
        assert available == 16 * (1 + len(history))
        observed.append(available)
        return result

    monkeypatch.setattr(value.paired.cash_direct, "feedback", inspect)
    asyncio.run(value.execute(exp, root, spec))
    assert set(observed) == {16, 32, 48, 64}
    report = value.archive(exp, root, tmp_path / "archive")
    assert report == value.archive(exp, root, tmp_path / "archive")
    assert report["total"]["logical"] - report["total"]["requests"] == 56 * (len(exp.VERSIONS) - 1)
    record = value.review.base.collect(root, exp.VERSIONS)
    group = record["results"]["rental"]
    if three:
        from packages.benchmark.skillopt_value_review import (
            export,
            export_decisions,
            official_texts,
        )

        assert export(tmp_path / "archive") == report["total"]
        export_decisions(tmp_path / "archive")
        assert len((tmp_path / "archive" / "decisions.tsv").read_text().splitlines()) == 25
        group["official"]["trace"]["attempts"][0]["decision_inputs"] = []
        with pytest.raises(StopSearch, match="custom feedback"):
            official_texts(spec["tasks"]["rental"], group)
    direct = group["direct"]
    training = value.base.training(spec["tasks"]["rental"], "B")
    direct["receipts"][28]["request_sha256"] = "altered"
    with pytest.raises(StopSearch, match="direct feedback drift"):
        value.direct_texts(training, direct)
    direct["receipts"][0]["content"] = "altered"
    with pytest.raises(StopSearch, match="non-identical prefix"):
        value.review.check_sharing(group, arms=value.ARMS, fork_at_rewrite=False)


def test_three_protocol_and_holdout():
    pytest.importorskip("skillopt")
    from packages.benchmark.skillopt_value_study import ThreeWay

    plan = ThreeWay().plan()
    assert plan["max_calls"] == 6 * plan["training_cap"][0] + 2 * plan["test_cap"][0] == 13840
    assert plan["max_micro"] == 6 * plan["training_cap"][1] + 2 * plan["test_cap"][1] == 46_000_000
    assert plan["arms"]["enhanced"] == V3Study("v3").options("change")
    assert plan["arms"]["official"] == {
        "update_mode": "rewrite_from_suggestions",
        "gate_appendix": True,
        "verify_suggestions": False,
        "repeat_mode": "off",
        "history": False,
    }
    check_holdout(plan, 8)
