"""No live entry point. Check actual frozen receipts when present and exercise the fixture."""

import asyncio
import gzip
import json
import re
from copy import deepcopy
from unittest.mock import patch

import httpx
import pytest

from packages.benchmark import gepa_skill_v3 as v
from packages.benchmark import gepa_skill_v3_review as audit
from packages.benchmark.finqa_g02_search import StopSearch
from packages.benchmark.materials import canonical, load

pytest.importorskip("gepa")
pytest.importorskip("skillopt")


@pytest.fixture(scope="module", autouse=True)
def offline():
    with patch.object(
        httpx.AsyncHTTPTransport, "handle_async_request", v.matched.joint.prior.replay.deny
    ):
        yield


def number(text, label):
    return int(re.search(label + r"(\d+)", text).group(1))


def independently_grade(name, q):
    if name == "rental":
        base = (
            number(q, "共登记")
            - number(q, "送修")
            - number(q, "另有")
            + number(q, "其中")
            - number(q, "前单还缺")
        )
        need = number(q, "本次计划租")
        free = max(0, base + number(q, "中已有"))
        blocked = "关闭" if "撤销" in q else "等款" if "非月结未付" in q else None
        sent = 0 if blocked or ("一次交齐" in q and free < need) else min(free, need)
        return {
            "处理": blocked or ("候补" if not sent else "全发" if sent == need else "分发"),
            "发运": sent,
            "排队": 0 if blocked else need - sent,
            "快线": sent >= 2 and "急件" in q,
            "复查": sent > 0 and (sent < need or sent > base),
        }
    day, start, end = map(
        int, re.search(r"排期为本月(\d+)日，授权期本月(\d+)日至(\d+)日", q).groups()
    )
    quota = (
        number(q, "额度")
        - number(q, "已播")
        - number(q, "冻结")
        + number(q, "重复")
        + number(q, "本单占")
    )
    grace = "回看" in q and day - end in (1, 2)
    if "已下架" in q:
        action = "撤播"
    elif "仅限本地" in q or not (start <= day <= end or grace):
        action = "拒播"
    elif "待审" in q:
        action = "等审"
    elif quota == 0 and "正片" in q:
        action = "等额"
    else:
        action = "放行"
    ok = action == "放行"
    charged = int(ok and "正片" in q)
    return {
        "处理": action,
        "余次": quota - charged,
        "扣次": charged,
        "加标": ok and (grace or "外区" in q),
        "复审": ok and (grace or (charged == 1 and quota == 1)),
    }


def test_live_plan_families_and_independent_labels():
    spec = v.plan(2)
    assert spec["max_calls"] == 6464 and spec["max_micro"] == 32000000
    assert sorted(i for batch in spec["schedule"] for i in batch) == list(range(64))
    for n, t in spec["tasks"].items():
        test = [c for k, c in t["cases"].items() if k.startswith("T")]
        assert len(test) == 32 and len({c["family_id"] for c in test}) == 8
        old = {
            tuple(sorted(v.matched.joint.prior.numbers(c["question"])))
            for i in range(11)
            for c in v.matched.joint.task(n, variant=i)["cases"].values()
        }
        for c in test:
            q = c["question"]
            assert tuple(sorted(v.matched.joint.prior.numbers(q))) not in old
            assert canonical(independently_grade(n, q)) == c["expected_answer"]


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    folder = tmp_path_factory.mktemp("gepa-v3") / "mock"
    asyncio.run(v.execute(folder, v.plan(2, mock=True)))
    return audit.collect(folder)


def test_mock_full_round_trip(mock):
    summary = audit.assess(mock)
    assert summary["mode"] == "mock"
    assert summary["usage"]["logical"] - summary["usage"]["requests"] == 168
    for n, b in summary["businesses"].items():
        assert b["p0"]["complete"]
        assert len(set(mock["frozen"][n].values())) * 64 == b["test_usage"]["requests"]
        assert all(
            not a["changed_after_two"] or a["recurrence_from_r2"] is not None
            for a in b["arms"].values()
        )


def test_gepa_feedback_rejected_if_tampered(mock):
    run = deepcopy(mock["results"]["airing"]["double"])
    row = next(r for r in run["receipts"] if r["role"] == "optimizer")
    row["editor_input"]["messages"][1]["content"] += "CHANGED"
    with pytest.raises(StopSearch, match="editor drift"):
        audit.replay("airing", mock["plan"]["tasks"]["airing"], "double", run)


@pytest.mark.parametrize("damage", ["missing", "duplicated", "cost", "trial", "content"])
def test_invalid_holdout_fails_closed(mock, damage):
    tests = deepcopy(mock["results"]["rental"]["tests"])
    rows = tests[1]["receipts"]
    if damage == "missing":
        rows.pop()
    if damage == "duplicated":
        rows.append(rows[1])
    if damage == "cost":
        rows[0]["cost"] += 1
    if damage == "trial":
        rows[0]["request_sha256"] = "other"
    if damage == "content":
        rows[0]["content"] = "invalid"
    with pytest.raises(StopSearch):
        audit.holdout(
            "rental", mock["plan"]["tasks"]["rental"], mock["frozen"]["rental"], tests, mock["plan"]
        )


def test_unchanged_recommendation_has_no_recurrence_denominator(mock):
    frozen = mock["frozen"]["rental"]
    # Keep the exact set of tested bodies. Add an alias for a path that never promoted.
    texts = {**frozen, "backup": frozen["double-final"], "double-final": frozen["double-r2"]}
    out = audit.holdout(
        "rental",
        mock["plan"]["tasks"]["rental"],
        texts,
        mock["results"]["rental"]["tests"],
        mock["plan"],
    )
    assert out["arms"]["double"]["recurrence_from_r2"] is None


@pytest.mark.skipif(not (v.ARCHIVE / "receipts.json.gz").exists(), reason="no frozen archive")
def test_real_offline_replay(tmp_path):
    with gzip.open(v.ARCHIVE / "receipts.json.gz", "rt") as f:
        record = json.load(f)
    assert canonical(audit.assess(record)) == canonical(load(v.ARCHIVE / "summary.json"))
    summary = load(v.ARCHIVE / "summary.json")
    audit.export_pairs(record, summary, tmp_path / "paired.tsv")
    assert (tmp_path / "paired.tsv").read_bytes() == (v.ARCHIVE / "paired.tsv").read_bytes()
