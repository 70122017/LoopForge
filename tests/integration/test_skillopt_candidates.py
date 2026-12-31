"""Verify the rendered wording, dependency on the old pool, and request isolation offline."""

import gzip
import json
import re
from collections import Counter

import pytest

from packages.benchmark import skillopt_candidates as study
from packages.benchmark import skillopt_candidates_review as audit


def read_rental(q):
    def num(pattern):
        return tuple(map(int, re.search(pattern, q).groups()))

    if "复核单" in q:
        stock, lock, repair, overlap, restored = num(
            r"器材总数(\d+)台。锁定外借(\d+)台，维修登记(\d+)台，两处重复(\d+)台。维修中另有(\d+)台"
        )
        need, old = num(r"本单订(\d+)台，还有在先订单应交(\d+)台")
    else:
        stock, repair, lock, overlap, restored = num(
            r"在库共(\d+)台，其中维修(\d+)台、锁定(\d+)台，两项重合(\d+)台。维修内另有已修好可用的(\d+)台"
        )
        old, need = num(r"旧单尚需(\d+)台，本次要(\d+)台")
    assert overlap + restored <= repair and overlap <= lock
    normal = stock - lock - repair + overlap
    free = max(0, normal + restored - old)
    sent = min(free, need)
    if sent < need and ("不可拆单" in q or "一次交齐" in q):
        sent = 0
    wait = need - sent
    if "撤销" in q or "非月结" in q:
        route = "关闭" if "撤销" in q else "等款"
        sent = wait = 0
    else:
        route = "全发" if not wait else "分发" if sent else "候补"
    return {
        "处理": route,
        "发运": sent,
        "排队": wait,
        "快线": sent >= 2 and ("加急" in q or "急件" in q),
        "复查": sent > 0 and (wait > 0 or sent + old > normal),
    }


def read_airing(q):
    def num(pattern):
        return tuple(map(int, re.search(pattern, q).groups()))

    if "复核单" in q:
        day, start, end = num(r"申请本月(\d+)日播放，许可自(\d+)日至(\d+)日")
        total, lock, held, used, dup = num(
            r"合同共(\d+)次，锁定(\d+)次（含本单预约(\d+)次），已使用(\d+)次，已用与锁定交叉(\d+)次"
        )
    else:
        start, end, day = num(r"本月授权从(\d+)日到(\d+)日，拟于(\d+)日播出")
        total, used, lock, dup, held = num(
            r"总计(\d+)次，已用(\d+)次，锁定(\d+)次。已用和锁定双计(\d+)次，锁定中另含本次预约(\d+)次"
        )
    assert 1 <= start <= end <= 28 and 1 <= day <= 28 and held + dup <= lock and dup <= used
    left = max(0, total - used - lock + dup + held)
    grace = "首播在授权期内的回看" in q and day - end in (1, 2)
    if "已下架" in q:
        route = "撤播"
    elif "仅限本地，申请外区" in q or not (start <= day <= end or grace):
        route = "拒播"
    elif "待审" in q:
        route = "等审"
    elif left == 0 and "正片" in q:
        route = "等额"
    else:
        route = "放行"
    allowed = route == "放行"
    cost = int(allowed and "正片" in q)
    return {
        "处理": route,
        "扣次": cost,
        "余次": left - cost,
        "加标": allowed and (grace or "外区" in q),
        "复审": allowed and (grace or (cost == 1 and left == 1)),
    }


def test_fresh_inputs():
    p = study.plan()
    with gzip.open(study.SOURCE / "receipts.json.gz", "rt") as f:
        old = json.load(f)
    for n, read in [("rental", read_rental), ("airing", read_airing)]:
        signatures = {
            tuple(sorted(study.prior.prior.numbers(c["question"])))
            for i in range(10)
            for c in study.prior.task(n, variant=i)["cases"].values()
        }
        for c in p["dev"][n].values():
            q = c["question"]
            assert study.canonical(read(q)) == c["expected_answer"]
            sig = tuple(sorted(study.prior.prior.numbers(q)))
            assert sig not in signatures
            signatures.add(sig)
        assert len(p["versions"][n]) == 8
        for v in p["versions"][n].values():
            assert (
                p["skills"][n][v["key"]] == old["results"][n][v["arm"]]["versions"][str(v["round"])]
            )
            assert p["skills"][n][v["retained"]] == old["frozen"][n][v["arm"] + "-final"]
    seen = Counter()
    for job in p["order"]:
        rep, n, k, arm, _ = job
        data = study.runner.payload(p, job)
        assert data == study.runner.site.post(p["skills"][n][arm], p["dev"][n][k]["question"])
        assert data["model"] == "deepseek-flash" and data["temperature"] == 0
        assert p["dev"][n][k]["expected_answer"] not in study.canonical(data)
        seen[rep, n, k, arm] += 1
    assert len(seen) == study.LIMIT and set(seen.values()) == {1}
    assert p["versions"]["airing"]["direct-3"]["key"] == "direct-2"
    assert study.digest(p) == "dd6666ee6a2d5827a5c94d52ec976c3718d67be8c8d9b302dce9704e0191713f"


def test_receipts_and_scores(tmp_path):
    report = audit.review(tmp_path)
    for file in ("answers.tsv", "candidates.tsv", "summary.json"):
        assert (tmp_path / file).read_bytes() == (study.ARCHIVE / file).read_bytes()
    with gzip.open(study.ARCHIVE / "receipts.json.gz", "rt") as f:
        raw = json.load(f)
    assert study.digest(raw) == "0a70339f5685e77df6f6e84293b0d738f74e42cb3a4ae2058d4ddb173cd79124"
    assert report["usage"]["micro_cny"] == 1656648
    assert report["usage"]["attempts"] == 1088 and not report["usage"]["missing"]
    p = study.plan()
    results = {}
    for job, row in zip(p["order"], raw["rows"], strict=True):
        rep, n, k, label, sha = job
        assert row["request_sha256"] == sha
        obj = json.loads(row["content"])
        ref = json.loads(p["dev"][n][k]["expected_answer"])
        assert obj.keys() == ref.keys() and all(type(obj[x]) is type(ref[x]) for x in ref)
        results[n, label, rep, k] = {x for x in ref if ref[x] == obj[x]}
    assert len(results) == 1088
    for n, g in report["businesses"].items():
        questions = p["dev"][n]
        for label, s in g["scores"].items():
            for i in (1, 2):
                correct = [results[n, label, i, k] for k in questions]
                assert s["hits"][i - 1] == sum(len(x) == 5 for x in correct)
                assert s["correct_fields"][i - 1] == sum(map(len, correct))
        for v in g["versions"].values():
            for other, pair in v["comparisons"].items():
                for i, d in enumerate(pair, 1):
                    loss = [results[n, other, i, k] - results[n, v["key"], i, k] for k in questions]
                    assert d["fields"] == sum(map(len, loss))
                    assert (
                        d["net"]
                        == g["scores"][v["key"]]["hits"][i - 1] - g["scores"][other]["hits"][i - 1]
                    )
                    assert d["clean"] == (d["net"] > 0 and not any(loss))
            assert not all(d["clean"] for d in v["comparisons"]["seed"])
        assert len(g["unresolved"]) == 14
        assert not any(x["beats_retained"] for x in g["arms"].values())
        assert g["arms"]["direct"]["retained"] in g["arms"]["direct"]["top"]
    rental, airing = [report["businesses"][n]["arms"]["official"] for n in ("rental", "airing")]
    assert rental["top"] == ["official-3"] and rental["top_gap"] == 3
    assert airing["top"] == ["official-4"] and airing["top_gap"] == 1.5
    assert len(rental["cross"]["A"]["winners"]) == 4
    assert airing["cross"]["B"]["gap"] == -1.25
    assert sum("余次" in x["never_correct"] for x in airing["unresolved"].values()) == 16
    raw["rows"][0], raw["rows"][1] = raw["rows"][1], raw["rows"][0]
    with pytest.raises(study.runner.site.StopSearch, match="wrong order"):
        audit.group(p, raw)


def test_rank_and_field_regression():
    assert audit.ranks([8, 8, 5, 5]) == [3.5, 3.5, 1.5, 1.5]
    assert audit.spearman([8, 8, 5, 5], [11.5, 12.5, 14.5, 14]) == -0.8944
    assert audit.spearman([1, 1], [2, 3]) is None
    before = {"a": {"ok": False, "fields": set()}, "b": {"ok": False, "fields": {"x"}}}
    after = {"a": {"ok": True, "fields": {"x"}}, "b": {"ok": False, "fields": set()}}
    diff = audit.delta(before, after)
    assert diff["net"] == 1 and diff["lost"] == {"b": ["x"]} and not diff["clean"]
