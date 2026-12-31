"""Only HTTP doubles. No real key or holdout is used."""

import json

import httpx
import pytest

from packages.benchmark import g05_paired as run
from packages.benchmark.materials import canonical, load
from packages.optimizers.instruction_evolution import IncompleteRun


def test_dry_run_binds_distinct_materials_and_cost(capsys):
    run.main([])
    result = json.loads(capsys.readouterr().out)
    assert result["cases"] == 24 and result["max_requests"] == 128
    assert result["max_cny"] == 1 and len(result["settings"]) == 64
    assert not run.material("venue")[0].prefix.startswith("---")
    assert run.material("collection")[0].prefix.startswith("---")
    with pytest.raises(run.StopSearch):
        run.material("other")


@pytest.mark.asyncio
async def test_development_pair_uses_only_frozen_material_and_common_meter(tmp_path):
    root = tmp_path / "study"
    questions = {}
    forbidden = []
    for name in run.HASHES:
        task, cases = run.material(name)
        forbidden.append(load(run.EXAMPLES / "g05_paired" / (name + ".json"))["grading_only"])
        for case in cases:
            questions[case.question] = task, case
    requests = []

    def respond(request):
        data = json.loads(request.content)
        assert str(request.url) == run.ENDPOINT
        assert all(rule not in request.content.decode() for rule in forbidden)
        assert not request.headers.get("authorization")
        assert (root / f"attempt-{len(requests) + 1:03}.json").is_file()
        system, user = [m["content"] for m in data["messages"]]
        requests.append(data)
        if system in (run.EDITOR, run.BOUNDARY_EDITOR):
            packet = json.loads(user)
            assert len({questions[r["question"]][0].prefix for r in packet["cases"]}) == 1
            group = packet["groups"][0]
            content = {
                "action": "patch",
                "find": packet["editable_region"],
                "parent_hash": packet["parent_hash"],
                "replace": "局部纠正。" if packet["last_rejection"] else "修改过宽。",
                "evidence_ids": group["ids"],
                "preserve_ids": ["D02"],
                "prediction": "保留正确输出",
            }
        else:
            task, case = questions[user]
            assert system.startswith(task.prefix) and system.endswith(task.suffix)
            content = case.expected.copy()
            if task.editable in system and case.ident in ("D01", "D07"):
                content["route"] = "desk" if "desk" in task.allowed_literals else "return"
            if "修改过宽" in system and case.ident == "D02":
                content["count"] = 0
        return httpx.Response(
            200,
            json={
                "model": run.MODEL,
                "choices": [{"message": {"content": canonical(content)}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 30,
                    "prompt_cache_hit_tokens": 10,
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        seal = run.preview()["settings"]
        with pytest.raises(run.StopSearch):
            await run.study(http, root, "bad")
        assert not root.exists()
        summary = await run.study(http, root, seal)
        assert run.verify(root) == summary
        assert summary["usage"]["requests"] == len(requests) == 78
        for outcome in summary["tasks"].values():
            assert outcome["status"] == "paired"
            assert outcome["initial"] == 10 and outcome["parent"] == 10
            assert outcome["arms"]["B"]["complete_repair"]
            assert outcome["attempts"][-1]["cached"]
        with pytest.raises(FileExistsError):
            await run.study(http, root, seal)
        (root / "seal.json").write_text("{}")
        with pytest.raises(run.StopSearch):
            run.verify(root)


@pytest.mark.asyncio
async def test_failed_request_is_recorded_once_and_no_score_is_returned(tmp_path):
    root = tmp_path / "study"

    def respond(request):
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(IncompleteRun):
            await run.study(http, root, run.preview()["settings"])
    assert len(list(root.glob("attempt-*.json"))) == 1
    assert not (root / "summary.json").exists()
