"""Offline checks only. Reference drafts are experimental inputs, never selected candidates."""

import asyncio
import csv
import gzip
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark import skill_diagnostic as diag
from packages.benchmark import skill_diagnostic_review as audit


def test_frozen_development_scope():
    p = diag.plan()
    assert len(p["order"]) == 1152
    jobs = Counter()
    for job in p["order"]:
        rep, n, k, a, _ = job
        body = diag.payload(p, job)
        c = p["dev"][n][k]
        assert c["partition"] == "train" and k.startswith("D")
        assert body["messages"] == [
            {"role": "system", "content": p["skills"][n][a]},
            {"role": "user", "content": c["question"]},
        ]
        assert c["expected_answer"] not in json.dumps(body, ensure_ascii=False)
        assert (
            body["model"] == "deepseek-flash"
            and body["temperature"] == 0
            and body["max_tokens"] == 192
        )
        assert body["thinking"] == {"type": "disabled"} and "tools" not in body
        jobs[rep, n, k, a] += 1
    assert len(jobs) == 1152
    p["dev"]["rental"]["D01"]["question"] = "changed"
    with pytest.raises(diag.site.StopSearch, match="payload drift"):
        diag.payload(p, p["order"][0])


def test_rights_precedence():
    text = "欲播26日，授权区间2日至24日；锁定4次（本次占1），已用10次，重复统计2次，合同总次数11；全区，外区播放；首播在授权期内的回看；已审。"
    assert diag.airing_label(text) == {
        "处理": "放行",
        "余次": 0,
        "扣次": 0,
        "加标": True,
        "复审": True,
    }
    assert diag.airing_label(text.replace("回看", "预告"))["处理"] == "拒播"
    assert diag.airing_label(text.replace("26日", "27日").replace("已审", "待审"))["处理"] == "拒播"
    assert (
        diag.airing_label(text.replace("全区", "仅限本地").replace("已审", "已下架"))["处理"]
        == "撤播"
    )
    assert diag.airing_label(text.replace("26日", "24日").replace("回看", "正片"))["处理"] == "等额"


def test_prepaid_waves_and_no_retries(tmp_path, monkeypatch):
    calls = []

    def timeout(req):
        calls.append(req)
        raise httpx.ReadTimeout("offline")

    async def run(path):
        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout)) as c:
            return await diag.execute(diag.plan(), path, c)

    result = asyncio.run(run(tmp_path / "first"))
    assert len(calls) == len(result["rows"]) == 12
    assert all("error" in r for r in result["rows"])
    monkeypatch.setattr(diag, "CAP", result["micro_cny"] - 1)
    assert not asyncio.run(run(tmp_path / "capped"))["rows"]
    assert len(calls) == 12


def test_archived_results(tmp_path):
    meta = audit.review(tmp_path)
    assert meta["attempts"] == 1152 and not meta["missing"]
    assert meta["micro_cny"] == 1254204
    for file in ("cases.tsv", "slices.tsv", "fields.tsv", "summary.json"):
        assert (tmp_path / file).read_bytes() == (diag.ARCHIVE / file).read_bytes()
    with gzip.open(diag.ARCHIVE / "receipts.json.gz", "rt") as f:
        result = json.load(f)
    p = diag.plan()
    assert diag.digest(result) == "d6228e6a0d67840f6c8829aae4c2396935db2f51632cb7c0dc132e9e7732494d"
    with (tmp_path / "cases.tsv").open() as f:
        cases = {(r["business"], r["case"], r["arm"]): r for r in csv.DictReader(f, delimiter="\t")}
    assert len(cases) == 384
    # Independent of the production grader. Count exact typed JSON objects, not pooled fields.
    for (rep, n, k, a, h), r in zip(p["order"], result["rows"], strict=True):
        row = cases[n, k, a]
        assert h == r["request_sha256"] and r["content"] == row[f"answer_{rep}"]
        obj = json.loads(r["content"])
        expected = json.loads(p["dev"][n][k]["expected_answer"])
        assert set(obj) == set(expected) and all(
            type(obj[f]) is type(v) for f, v in expected.items()
        )
        assert (obj == expected) == (row["trials"][rep - 1] == "1")
        if expected["处理"] == "分发":
            assert obj["发运"] != expected["发运"]
    for (n, k, a), r in cases.items():
        ref = json.loads(r["reference"])
        values = [json.loads(r[f"answer_{i}"]) for i in (1, 2, 3)]
        passed = {f for f, v in ref.items() if sum(x[f] == v for x in values) >= 2}
        assert ",".join(sorted(passed)) == r["right"]
        assert sum(x == ref for x in values) == int(r["hits"])
        assert int(r["majority"]) == int(sum(x == ref for x in values) >= 2)
    result["rows"].pop()
    result["micro_cny"] = sum(r["cost"] for r in result["rows"])
    detail, _ = audit.compare(p, audit.group(p, result))
    assert len(detail) == 381
