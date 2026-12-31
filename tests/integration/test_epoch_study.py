"""No credentials or network required for the three-condition cohort."""

import asyncio
import json
from collections import Counter

import httpx
import pytest

from packages.benchmark.epoch_cases import course, printing
from packages.benchmark.epoch_study import (
    ARMS,
    CAP,
    ENDPOINT,
    GRADER,
    SEEDS,
    SPLITS,
    TEST_CAP,
    Study,
    changes,
    plan,
    post,
    score,
    train,
)
from packages.benchmark.finqa_g02_search import StopSearch
from packages.loop_core.budget import ResourceBudgetExhausted


def test_limits_and_splits():
    p = plan()
    k = len(SEEDS)
    assert (
        2 * k * (sum(p["target_max"].values()) + len(ARMS) * (p["optimizer_max"] + 2))
        + 40 * (1 + 9 * k)
        == 4992
        <= p["max_requests"]
    )
    assert k * 6 * CAP + 2 * TEST_CAP == p["max_micro"]
    for task in p["tasks"].values():
        cases = task["cases"]
        assert Counter(x["partition"] for x in cases.values()) == SPLITS
        assert len({x["family_id"] for x in cases.values()}) == 13
        for c in cases.values():
            assert c["expected_answer"] not in c["question"]


def test_reference_boundaries():
    assert course("01P11010")[1] == {
        "处理": "候补",
        "占席": False,
        "催缴": False,
        "通知": True,
        "复核": False,
    }
    assert course("01P11101")[1] == {
        "处理": "录取",
        "占席": True,
        "催缴": True,
        "通知": False,
        "复核": True,
    }
    assert course("00F11000")[1]["处理"] == "补件"
    assert course("10F11000")[1]["处理"] == "撤销"
    assert printing("20/20/4/2/1/0/4/S/0")[1] == {
        "合格": 15,
        "补印": 8,
        "动作": "补印",
        "优先": False,
        "复核": True,
    }
    assert printing("20/20/4/2/1/5/4/S/1")[1] == {
        "合格": 20,
        "补印": 0,
        "动作": "交付",
        "优先": False,
        "复核": False,
    }
    assert printing("20/20/4/2/1/0/4/B/1")[1] == {
        "合格": 15,
        "补印": 0,
        "动作": "停止",
        "优先": False,
        "复核": False,
    }


def test_wrong_to_wrong_can_lose_correct_fields():
    task = plan()["tasks"]["course"]
    case = task["cases"]["T01"]
    original = json.loads(case["expected_answer"])
    original["占席"] = not original["占席"]
    before = {i: score(GRADER, case, json.dumps(original)) for i in range(20)}
    original["复核"] = not original["复核"]
    after = {**before, 2: score(GRADER, case, json.dumps(original))}
    assert changes(before, after) == {
        "correct": 0,
        "fixed": [],
        "regressed": [],
        "lost": {2: ["复核"]},
        "fields": 1,
    }


def test_reject_leaks_repeated_test_and_budget(tmp_path):
    p = plan()["tasks"]["course"]
    slots = asyncio.Semaphore(1)
    study = Study(tmp_path / "train", p, "A", 17, "mock", slots)
    q = p["cases"]["T01"]["question"]
    prompt = post(p["seed"], q)
    with pytest.raises(StopSearch, match="locked"):
        study.scope(prompt, "target", {q})
    editor = post("optimize", p["cases"]["V01"]["question"])
    editor.update(temperature=0.7, max_tokens=4096)
    with pytest.raises(StopSearch, match="leak"):
        study.scope(editor, "optimizer", set())
    held = Study(tmp_path / "test", p, "test", None, "mock", slots, frozen={"original": p["seed"]})
    assert held.scope(prompt, "target", {q}) == "T01"
    with pytest.raises(StopSearch, match="invalid test"):
        held.scope(prompt, "target", {q})
    study.cap = 1
    q = p["cases"]["D02"]["question"]
    request = httpx.Request("POST", ENDPOINT, json=post(p["seed"], q))
    with pytest.raises(ResourceBudgetExhausted, match="CNY"):
        asyncio.run(study.send("A", "target", {q}, request, None))
    assert not study.calls


def test_epoch_study_sites(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")

    async def offline(*args):
        pytest.fail("network not allowed")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    p = plan()["tasks"]["print"]
    study = Study(tmp_path / "C", p, "C", 17, "mock", asyncio.Semaphore(1))
    result = asyncio.run(train(study, "offline"))
    assert result["trace"]["upstream"]["steps"] == 6
    assert [x["decision"] for x in result["trace"]["slow_updates"]] == [
        "accepted",
        "insufficient_gain",
    ]
    assert sum(x["role"] == "target" for x in study.rows) == 388
    assert all(x["case"] is None or not x["case"].startswith("T") for x in study.rows)


def test_frozen_epoch_study_reconciles_without_network():
    import gzip

    from packages.benchmark.epoch_review import ARCHIVE, digest, load, review

    record = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
    report = review(record)
    assert digest(report) == digest(load(ARCHIVE / "summary.json"))
    assert report["totals"]["requests"] == 2763
    assert report["totals"]["unconfirmed"] == 12
    assert not any(r["passed"] for d in report["tasks"].values() for r in d["runs"].values())
    record["results"]["print"]["search"]["41-C"]["unconfirmed"][0]["request_sha256"] = ""
    with pytest.raises(StopSearch, match="unconfirmed request drift"):
        review(record)


def test_p0_replays_archived_failures_on_current_adapter(monkeypatch):
    import gzip

    from packages.benchmark.epoch_review import ARCHIVE, check_p0

    pytest.importorskip("skillopt")

    async def offline(*args):
        pytest.fail("offline replay reached network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    record = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
    report = asyncio.run(check_p0(record))
    assert len(report) == 12
    assert sum(bool(r.get("unchanged")) for r in report.values()) == 5
    continued = [r for r in report.values() if "issue" in r]
    assert Counter(r["issue"]["code"] for r in continued) == {"invalid_json": 4, "missing_field": 2}
    assert Counter(r["next_request"] for r in continued) == {"optimizer": 5, "target": 1}
    assert report["course-41-C"]["issue"]["field"] == "patch"
    assert report["print-17-B"]["issue"]["field"] == "selected_indices"
    assert report["print-17-B"]["indices"] == [0, 1, 2]
    assert report["print-41-C"] == {
        "confirmed": 401,
        "retained": 7,
        "avoided": 12,
        "used_micro": 1071568,
        "remaining_micro": 178432,
        "required_micro": 288644,
        "targets": 20,
    }


def test_batch_reserves_even_unscheduled_requests(tmp_path):
    from packages.benchmark.epoch_study import reservation

    p = plan()["tasks"]["print"]
    m = Study(tmp_path / "mock", p, "B", 41, "mock", asyncio.Semaphore(1))
    jobs = [post(p["seed"], p["cases"][i]["question"]) for i in ("D01", "D02", "D03")]
    total = sum(reservation(httpx.Request("POST", ENDPOINT, json=d).content, d) for d in jobs)

    async def execute(d):
        req = httpx.Request("POST", ENDPOINT, json=d)
        return await m.send("B", "target", set(m.qid), req, None)

    async def probe():
        m.cap = total - 1
        with pytest.raises(ResourceBudgetExhausted, match="CNY"):
            await m.target_batch(jobs, lambda d: d, execute, 1)
        assert not m.calls and not m.rows and not m.used
        m.cap = total
        m.limits["max_target_calls"] = 2
        with pytest.raises(ResourceBudgetExhausted, match="max_target_calls"):
            await m.target_batch(jobs, lambda d: d, execute, 1)
        assert not m.calls and not m.rows and not m.used
        m.limits["max_target_calls"] = 3
        await m.target_batch(jobs, lambda d: d, execute, 1)
        assert len(m.rows) == m.calls["target"] == 3
        assert 0 < m.used == sum(r["cost"] for r in m.rows) < total
        assert not m.reserved and m.pending is None

    asyncio.run(probe())


@pytest.mark.parametrize("cancel", [False, True])
def test_dispatch_drains_receipts_and_stops_next_window(tmp_path, cancel):
    p = plan()["tasks"]["course"]
    m = Study(tmp_path / "probe", p, "A", 17, "offline", asyncio.Semaphore(3))
    jobs = [post(p["seed"], p["cases"][i]["question"]) for i in ("D01", "D02", "D03", "D04")]
    started = asyncio.Event()
    release = asyncio.Event()

    async def execute(d):
        req = httpx.Request("POST", ENDPOINT, json=d)

        async def transport(request):
            if d is jobs[2]:
                started.set()
            if d is jobs[0] and not cancel:
                return httpx.Response(400, request=request)
            await release.wait()
            return httpx.Response(
                200,
                request=request,
                json={
                    "model": d["model"],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                    "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                },
            )

        return await m.send("A", "target", set(m.qid), req, transport)

    async def probe():
        batch = asyncio.create_task(m.target_batch(jobs, lambda d: d, execute, 3))
        await asyncio.wait_for(started.wait(), 3)
        if cancel:
            batch.cancel()
        await asyncio.sleep(0)
        assert not batch.done()
        release.set()
        with pytest.raises(asyncio.CancelledError if cancel else StopSearch):
            await batch
        assert m.calls["target"] == len(m.rows) == 3
        assert [r["case"] for r in m.rows if r] == (["D01"] if cancel else []) + ["D02", "D03"]
        assert len(list(m.directory.glob("call-*/meta.json"))) == (3 if cancel else 2)
        assert not m.retries and m.pending is None and not m.reserved

    asyncio.run(probe())
