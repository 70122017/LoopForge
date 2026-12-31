"""Mock transport only. No test opens any holdout file."""

import json

import httpx
import pytest

from packages.benchmark import g05_memory_ablation as s
from packages.benchmark.materials import canonical, digest, load


def mock(tmp_path, errors=2):
    calls = []
    lookup = {
        row["question"]: (split, row["id"])
        for split in ("pilot", "dev", "validation")
        for row in s.read(split)
    }
    labels = {split: s.read(split, answers=True) for split in ("pilot", "dev", "validation")}

    def respond(req):
        assert str(req.url) == s.base.ENDPOINT and "authorization" not in req.headers
        system, user = (m["content"] for m in json.loads(req.content)["messages"])
        calls.append(user)
        if user in lookup:
            split, i = lookup[user]
            assert system.startswith(s.TASK.prefix) and "expected" not in system
            y = labels[split][i].copy()
            if split == "pilot" and int(i[1:]) <= errors:
                y["term_years"] = 88
            elif split == "dev":
                if (
                    i in ("D04", "D05")
                    and "同时" not in system
                    and not (i == "D04" and "首改" in system)
                ):
                    y["term_years"] = 7
            elif split == "validation":
                assert (tmp_path / "search" / "frozen.json").exists()
                if "同时" not in system:
                    y["issuer"] = "错误"
        else:
            assert system == s.SHARED_EDITOR
            q = json.loads(user)
            assert all(lookup[row["question"]][0] == "dev" for row in q["cases"])
            assert all(text not in user for text, (split, _) in lookup.items() if split != "dev")
            if q["editable_region"] == s.TASK.editable:
                replacement = "首改"
            elif "history" in q:
                replacement = "同时修复"
            else:
                replacement = None
            y = {"action": "no_change", "reason": "无新增修复"}
            if replacement:
                y = {
                    "action": "patch",
                    "parent_hash": q["parent_hash"],
                    "find": q["editable_region"],
                    "replace": replacement,
                    "evidence_ids": ["D04", "D05"],
                    "preserve_ids": [r["id"] for r in q["cases"] if r["passed"]],
                    "prediction": "模拟",
                }
        return httpx.Response(
            200,
            json={
                "model": s.base.MODEL,
                "choices": [{"message": {"content": canonical(y)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 90},
            },
        )

    return calls, httpx.MockTransport(respond)


@pytest.mark.asyncio
@pytest.mark.parametrize("errors", [0, 1, 2])
async def test_stages(tmp_path, errors):
    calls, transport = mock(tmp_path, errors)
    p = tmp_path / "pilot"
    p.mkdir()
    async with httpx.AsyncClient(transport=transport) as client:
        prior = await s.pilot(p, client)
        assert await s.pilot(p) == prior
        assert len(calls) == 8 and len(prior["content_errors"]) == errors
        out = tmp_path / "search"
        if errors < 2:
            with pytest.raises(s.StopSearch, match="gate"):
                await s.search(out, prior, ["P01", "P02"], client)
            assert not out.exists() and len(calls) == 8
            return
        out.mkdir()
        ids = list(prior["content_errors"])
        with pytest.raises(s.StopSearch):
            await s.search(out, prior, ["P01", "P01"], client)
        result = await s.search(out, prior, ids, client)
        assert [result["dev"][k]["metrics"]["correct"] for k in "ABCDE"] == [18, 19, 19, 19, 20]
        assert result["validation"]["unique"] == 3
        assert len(result["validation"]["pairs"]["E-D"]["delta"]["fixed"]) == 20
        assert result["total"]["requests"] == len(calls) <= 275
        assert result["total"]["peak_uncached_cny"] < 1
        assert digest(await s.search(out, prior, ids)) == digest(result)
        r = out / "receipt-001.json"
        r.write_text(canonical({**load(r), "content": "tampered"}))
        with pytest.raises(s.StopSearch):
            await s.search(out, prior, ids)


@pytest.mark.asyncio
async def test_caps_and_denied_inputs(tmp_path):
    w = s.Wire(tmp_path, object(), [{"input": 499999, "output": 0}])
    job = [s.messages("x", "y")]
    with pytest.raises(s.StopSearch, match="CNY"):
        await w.batch("D", "C1", "g05_edit", job)
    with pytest.raises(s.StopSearch):
        await w.batch("V", "frozen", "g05_edit", job)
    w.counts["edit"] = 7
    with pytest.raises(s.StopSearch, match="cap"):
        await w.batch("D", "M3", "g05_edit", job)
    assert not list(tmp_path.iterdir())
    for answers in [False, True]:
        with pytest.raises(s.StopSearch):
            s.read("holdout", answers=answers)


def test_preview_offline(capsys):
    s.main([])
    assert json.loads(capsys.readouterr().out)["external_requests"] == 0
    for args in [["--pilot", "bad"], ["--compare", "bad", "--confirm-275-requests-1-cny"]]:
        with pytest.raises(SystemExit):
            s.main(args)


@pytest.mark.asyncio
async def test_portable_trial_rebuilds_48_requests_without_any_editor(tmp_path):
    """Only two historical D snapshots and this experiment's tested partitions are needed."""
    data = load(s.ROOT / "docs/checkpoints/2026-12-22/g05a-ablation.json")
    assert data["seals"] == {
        "pilot": "b4154def78d9f9aba2f59b2b8b31760149af012d887966ec568b72311eb2de51",
        "search": "af2e343b49b955d4cd94376a081efe746bcf1d4b7d1de1f4e7a5c32067467cbe",
    }
    assert data["historical_control"] == await s.history_check()
    attempts = ("n", "stage", "arm", "role", "body", "input_bound", "reserve")
    schedule = []
    for stage in ("pilot", "search"):
        here = tmp_path / stage
        here.mkdir()

        def save(name, obj, directory=here):
            (directory / (name + ".json")).write_text(canonical(obj), encoding="utf-8")

        save("protocol", data["protocol"])
        save("result", data[stage])
        save("seal", {"sha256": data["seals"][stage]})
        for number, receipt in enumerate(data["receipts"][stage], 1):
            assert receipt["role"] == "g05_answer" and receipt["n"] == number
            save(f"attempt-{number:03}", {key: receipt[key] for key in attempts})
            save(f"receipt-{number:03}", receipt)
            if receipt["stage"] == "V":
                schedule.append(receipt["body"])
        if stage == "search":
            save("schedule", schedule)
            save("verified", {"pilot": data["seals"]["pilot"], "ids": data["verified"]})
            save("development", data["development"])
            save("frozen", data["frozen"])
    prior = await s.pilot(tmp_path / "pilot")
    assert prior["content_errors"] == {
        "P06": ["actual_issue_amount"],
        "P08": ["actual_issue_amount"],
    }
    result = await s.search(tmp_path / "search", prior, data["verified"])
    assert result["total"]["requests"] == 48
    assert not result["attempts"] and data["editor_calls"] == 0
    assert data["outcome"] == "not_triggered_perfect_baseline" and data["history_effect"] is None
    assert result["dev"]["A"]["metrics"]["correct"] == 20
    assert result["validation"]["unique"] == 1
    assert result["validation"]["metrics"]["A"]["correct"] == 18
    only = next(iter(result["validation"]["sheets"].values()))
    assert {i: r["wrong"] for i, r in only.items() if not r["passed"]} == {
        "V01": ["term_years"],
        "V08": ["term_years"],
    }


def test_examined_labels_and_partitions():
    import re
    from datetime import date
    from decimal import Decimal

    amounts = {
        "P01": 375000000,
        "P02": 980300000,
        "P03": (Decimal("18.063") - 14) * 10**8,
        "P04": None,
        "P05": (Decimal("423.86") + Decimal("76.49")) * 10000 * 100,
        "P06": Decimal("1.0375") * 10**8 + 27085 * 10000,
        "P07": 609000000,
        "P08": Decimal("8.408") * 10**8 - 32087 * 10000,
    }
    assert amounts == {
        k: v["actual_issue_amount"] for k, v in s.read("pilot", answers=True).items()
    }
    seen = set()
    for split in ("pilot", "dev", "validation"):
        keys = s.read(split, answers=True)
        for case in s.read(split):
            i, q = case["id"], case["question"]
            y = keys[i]
            assert y["issuer"] in q and y["issuer"] not in seen
            seen.add(y["issuer"])
            assert set(y) == set(s.FIELDS) and all(s.typed(k, v) for k, v in y.items())
            if split == "pilot":
                continue
            if y["interest_start_date"]:
                dt = date.fromisoformat(y["interest_start_date"])
                assert f"{dt.year}年{dt.month}月{dt.day}日" in q
            months = re.search(r"(\d+)\s*个月", q)
            if months:
                assert y["term_years"] * 12 == int(months[1])
            if case["condition"] == "信息未定":
                assert all(
                    y[k] is None
                    for k in ("actual_issue_amount", "interest_start_date", "coupon_rate_pct")
                )
                continue
            if case["condition"] == "规模折算":
                lots = re.search(r"([\d.]+)\s*万(?:张|份)", q)
                assert Decimal(lots[1]) * 1000000 == y["actual_issue_amount"]
            if case["condition"] == "分项合计" or case["source"] == "差额回拨":
                values = [
                    Decimal(num) * (10000 if unit == "万" else 100000000)
                    for num, unit in re.findall(r"([\d.,]+)(亿|万)元", q.replace(",", ""))
                ]
                if case["source"] in ("双渠道确认", "持有人通告"):
                    assert sum(values[:2]) == y["actual_issue_amount"]
                else:
                    assert abs(values[0] - values[1]) == y["actual_issue_amount"]
    assert len(seen) == 48
