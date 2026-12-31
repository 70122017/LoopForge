import json

import httpx
import pytest

from packages.benchmark import matching_feedback as trial


def test_fields_and_scope():
    p = trial.protocol()
    assert p["history"]["D13"]["gained"] == ["/F1/units"]
    assert p["history"]["D15"]["gained"] == ["/F3/units"]
    assert p["arms"] == {"A": [], "B": ["history"], "C": ["contrast"], "D": ["history", "contrast"]}
    assert len({r["question"] for r in p["cases"]}) == 32
    assert not {r["family"] for r in p["cases"][16:]} & {r["family"] for r in p["cases"][:16]}
    assert 64 + 4 * (32 + p["limits"]["max_optimizer_calls"]) == p["max_calls"]
    assert p["max_micro_cny"] == 2_000_000
    assert all(c["question"] not in trial.canonical(p["history"]) for c in p["cases"][16:])


@pytest.mark.asyncio
async def test_feedback_matrix(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    plan = trial.protocol()
    by_question = {r["question"]: r for r in plan["cases"]}
    sent = []

    async def simulate(self, request):
        data = json.loads(request.content)
        system, user = [m["content"] for m in data["messages"]]
        sent.append(trial.digest(data))
        edit = {"op": "append", "content": "## 核查\n复查申请件数。"}
        if user in by_question:
            row = by_question[user]
            reply = (
                json.loads(row["expected_answer"])
                if "## 核查" in system or row["id"] in ("D02", "D10")
                else {}
            )
        else:
            assert not any(r["family"] in user for r in plan["cases"][16:])
            if "Failed Trajectories" in user:
                reply = {"patch": {"edits": [edit]}}
            elif "Successful Trajectories" in user:
                reply = {"patch": {"edits": []}}
            elif "Patches to merge" in user:
                reply = {"edits": [edit]}
            else:
                assert "update-size controller" in system
                reply = {"learning_rate": 1, "reasoning": "test"}
        return httpx.Response(
            200,
            request=request,
            json={
                "model": data["model"],
                "usage": {"prompt_tokens": 100, "completion_tokens": 40},
                "choices": [
                    {"message": {"content": trial.canonical(reply)}, "finish_reason": "stop"}
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulate)
    common = await trial.controls(tmp_path, plan, key="mock-transport-no-network")
    arms = await trial.search(tmp_path, plan, common, key="mock-transport-no-network")
    for a, r in arms.items():
        for channel, size in (("history", 2), ("contrast", 16)):
            assert sum(x[channel] for x in r["observed"]) == (
                size if channel in trial.ARMS[a] else 0
            )
    report = trial.report(plan, common, arms)
    assert report["calls"] == len(sent) <= 224
    assert report["retained"] == {k: k for k in "ABCD"}
    await trial.review({"plan": plan, "controls": common, "arms": arms, "report": report})
    assert report["calls"] == len(sent)


def test_reconstruct_invoices_independently():
    """Post movements chronologically, undo superseded ones and sum two variances."""
    for orders in trial.partitions().values():
        for row in orders:
            _, cutoff, lines, postings, invoices = row
            po = {k: (limit, price, pack) for k, limit, price, pack in lines}
            books = {k: [0, 0] for k in po}
            active = {}
            for d, ref, kind, k, q in sorted(postings):
                if d > cutoff or kind == "草":
                    continue
                if ref in active:
                    acc, field, amount = active.pop(ref)
                    books[acc][field] -= amount
                if kind == "撤":
                    continue
                n = q if type(q) is int else int(q[:-1]) * po[k][2]
                field, amount = int(kind == "核"), -n if kind == "退" else n
                books[k][field] += amount
                active[ref] = k, field, amount
            actual = trial.oracle(row)
            for i, (k, q, rate) in enumerate(invoices, 1):
                if k not in po:
                    units, gap, reason = 0, q * rate, "missing"
                else:
                    limit, ceiling, pack = po[k]
                    qty = q if type(q) is int else int(q[:-1]) * pack
                    stock, used = books[k]
                    units = max(0, min(qty, stock - used, limit - used))
                    books[k][1] += units
                    gap = (qty - units) * rate + units * max(rate - ceiling, 0)
                    reason = ("ok", "price", "qty", "both")[
                        2 * int(units < qty) + int(rate > ceiling)
                    ]
                assert actual[f"F{i}"] == {"units": units, "gap": gap, "reason": reason}


@pytest.mark.asyncio
async def test_archived_analyst_requests_differ_only_in_feedback(monkeypatch):
    pytest.importorskip("skillopt")
    record = trial.load(trial.ARCHIVE)
    cleaned = {a: [] for a in trial.ARMS}
    original = trial.FeedbackMeter.send

    async def inspect(self, arm, role, allowed, request, send):
        assert self.replay is not None
        data = json.loads(request.content)
        if role == "optimizer" and "Trajectories" in data["messages"][1]["content"]:
            user = data["messages"][1]
            user["content"] = "\n".join(
                s
                for s in user["content"].split("\n")
                if not s.startswith(("HistoricalObservation ", "ControlledContrast "))
            )
            cleaned[self.arm].append(trial.digest(data))
        return await original(self, arm, role, allowed, request, send)

    async def offline(*args, **kwargs):
        pytest.fail("archive review attempted a live request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    monkeypatch.setattr(trial.FeedbackMeter, "send", inspect)
    await trial.review(record)
    assert len(cleaned["A"]) == 3
    assert all(v == cleaned["A"] for v in cleaned.values())
    for arm, run in record["arms"].items():
        for channel, size in (("history", 2), ("contrast", 16)):
            assert sum(x[channel] for x in run["observed"]) == (
                size if channel in trial.ARMS[arm] else 0
            )
