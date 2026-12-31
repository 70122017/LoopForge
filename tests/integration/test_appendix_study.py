"""Test the paired appendix experiment without network access or an API key."""

import asyncio
import json

import httpx
import pytest

from packages.benchmark import appendix_study as exp


def test_gate_plan():
    pytest.importorskip("skillopt")
    spec = exp.plan()
    assert spec["max_calls"] == 9248 == 4 * spec["training_cap"][0] + 2 * spec["test_cap"][0]
    assert spec["max_micro"] == 31000000 == 4 * spec["training_cap"][1] + 2 * spec["test_cap"][1]
    for n, t in spec["tasks"].items():
        prior = exp.prior.task(n)["cases"]
        old = {tuple(sorted(exp.prior.numbers(r["question"]))) for r in prior.values()}
        for k, c in t["cases"].items():
            if not k.startswith("T"):
                assert c == prior[k]
            else:
                sig = tuple(sorted(exp.prior.numbers(c["question"])))
                assert sig not in old
                old.add(sig)
                assert c["partition"] == "locked_test" and c["family_id"].startswith(n + "-joint-")
        assert (
            len(old)
            == len({tuple(sorted(exp.prior.numbers(r["question"]))) for r in prior.values()}) + 32
        )


@pytest.mark.skipif(not exp.runtime.ARCHIVE.is_file(), reason="requires pinned Microsoft SkillOpt")
def test_gate_control(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    root = tmp_path / "sim"
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", exp.prior.replay.deny)
    sim = exp.Meter.simulate

    def notes(self, request, idx):
        if self.frozen:
            assert (root / "freeze.json").is_file()
            assert len(list(root.glob("*/*/search.json"))) == 4
        reply = sim(self, request, idx)
        user = json.loads(request.content)["messages"][1]["content"]
        if not idx and "Failed Trajectories" in user:
            body = json.loads(reply.json()["choices"][0]["message"]["content"])
            body["appendix_notes"] = [f"Check examples for step {self.round}."]
            return exp.base.prior.print_probe.response(
                request,
                {
                    "model": exp.base.site.MODEL,
                    "input": 100,
                    "output": 50,
                    "cached": 0,
                    "content": json.dumps(body),
                },
            )
        return reply

    monkeypatch.setattr(exp.Meter, "simulate", notes)
    asyncio.run(exp.execute(root, exp.plan()))
    record = exp.review.base.collect(root, exp.VERSIONS)
    result = exp.assess(record, tmp_path / "report")
    for n, g in result["businesses"].items():
        first = g["shared"]
        off, on = (record["results"][n][v] for v in exp.VERSIONS)
        assert first > 28
        assert off["receipts"][first]["request_sha256"] != on["receipts"][first]["request_sha256"]
        assert json.loads(on["receipts"][first - 1]["content"])["new_skill"]
        assert g["arms"]["on"]["carried_to_next"] == []
        assert g["test_usage"]["requests"] == 32 * len(set(record["frozen"][n].values()))
    assert result["total"]["requests"] == result["total"]["logical"] - sum(
        g["shared"] for g in result["businesses"].values()
    )
    on["trace"]["skill_aware_gate_appendix"] = False
    with pytest.raises(exp.base.site.StopSearch, match="wrong configuration"):
        exp.assess(record)


def test_check_all_holdout_references_from_rendered_facts():
    """Reparse the final text, independent of the generator's queue/set implementation."""
    import re

    def read(pattern):
        return int(re.search(pattern, q)[1])

    for n in ("rental", "airing"):
        checked = 0
        for k, row in exp.task(n)["cases"].items():
            if not k.startswith("T"):
                continue
            q = row["question"]
            if n == "rental":
                old = read(r"尚需(\d+)台")
                want = read(r"新单要(\d+)台")
                ordinary = (
                    read(r"设备共(\d+)台")
                    - read(r"占用(\d+)台")
                    - read(r"名单有(\d+)台")
                    + read(r"重合(\d+)台")
                )
                room = max(0, ordinary + read(r"另有(\d+)台") - old)
                blocked = "关闭" if "撤销" in q else "等款" if "非月结未付" in q else None
                sent = 0 if blocked or ("只接受一次交齐" in q and room < want) else min(room, want)
                ans = {
                    "发运": sent,
                    "排队": 0 if blocked else want - sent,
                    "处理": blocked or ("候补" if not sent else "全发" if sent == want else "分发"),
                    "快线": "急件" in q and sent >= 2,
                    "复查": sent > 0 and (sent < want or old + sent > ordinary),
                }
            else:
                day = read(r"拟排在(\d+)日")
                start = read(r"从(\d+)日起算")
                end = read(r"最晚到(\d+)日")
                assert 1 <= start <= end <= 28 and 1 <= day <= 28
                quota = max(
                    0,
                    read(r"合同限额(\d+)次")
                    - read(r"已用(\d+)次")
                    - read(r"锁定(\d+)次")
                    + read(r"重合(\d+)次")
                    + read(r"预留的(\d+)次"),
                )
                movie = "正片" in q
                grace = "回看" in q and day in (end + 1, end + 2)
                if "已下架" in q:
                    action = "撤播"
                elif "仅限本地" in q or not (start <= day <= end or grace):
                    action = "拒播"
                elif "待审" in q:
                    action = "等审"
                elif movie and quota == 0:
                    action = "等额"
                else:
                    action = "放行"
                ok = action == "放行"
                charge = int(ok and movie)
                ans = {
                    "处理": action,
                    "扣次": charge,
                    "余次": quota - charge,
                    "加标": ok and ("外区" in q or grace),
                    "复审": ok and (grace or movie and quota == 1),
                }
            assert json.loads(row["expected_answer"]) == ans, (n, k)
            checked += 1
        assert checked == 32
