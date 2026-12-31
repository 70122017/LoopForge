import json
from shutil import copyfile

import httpx
import pytest

from packages.benchmark import g05_claims as study
from packages.benchmark.materials import digest, load
from packages.optimizers.instruction_evolution import IncompleteRun
from tests.public_rehearsal import claims


@pytest.fixture(autouse=True)
def rehearsal(tmp_path, monkeypatch):
    # Keep the production loader and digest checks, including on a checkout with private data.
    for name in ("dev.json", "skill.md", "reference.md"):
        copyfile(study.MATERIALS / name, tmp_path / name)
    for split in ("validation", "holdout"):
        rows = claims(split)
        (tmp_path / f"{split}.json").write_text(json.dumps(rows))
        monkeypatch.setitem(study.HASHES, split, digest(rows))
    monkeypatch.setattr(study, "MATERIALS", tmp_path)


def test_preview_is_offline_and_refuses_unconfirmed_modes(capsys, monkeypatch):
    import dotenv

    monkeypatch.setattr(dotenv, "dotenv_values", lambda *a, **kw: pytest.fail("read project key"))
    study.main([])
    assert json.loads(capsys.readouterr().out)["split"] == [12, 12, 24]
    for args in (
        ["--live-search"],
        ["--release-once", "unsealed"],
        ["--confirm-137-requests-1-cny"],
    ):
        with pytest.raises(SystemExit):
            study.main(args)


def mock_exchange(*, change=True, regress=False):
    dev, val, held = [study.split(p) for p in ("dev", "validation", "holdout")]
    answers = {q: {"route": r, "amount": a} for _, _, q, r, a in dev + val + held}
    questions = {r[2] for r in dev}
    reference = study.material("reference.md").strip()
    seen = []

    def respond(request):
        body = json.loads(request.content)
        assert str(request.url) == study.ENDPOINT
        assert "authorization" not in request.headers
        system, user = (m["content"] for m in body["messages"])
        if system == study.EDITOR:
            data = json.loads(user)
            assert reference not in user
            assert {r["question"] for r in data["cases"]} == questions
            assert all(r[2] not in user for r in val + held)
            seen.append("edit")
            content = (
                {
                    "action": "patch",
                    "parent_hash": data["parent_hash"],
                    "find": data["editable_region"],
                    "replace": "测试替换。",
                    "evidence_ids": ["D01", "D05"],
                    "preserve_ids": ["D03"],
                    "prediction": "只修正网约车",
                }
                if change
                else {"action": "no_change", "reason": "证据不足"}
            )
        else:
            assert user in answers and len(body["messages"]) == 2
            seen.append(user)
            content = {**answers[user]}
            if study.task().editable in system and user in {dev[0][2], dev[4][2], held[2][2]}:
                content["route"] = "supply"
            if regress and "测试替换" in system and user == val[0][2]:
                content["amount"] = 0
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps(content, ensure_ascii=False)},
                    }
                ],
                "model": study.MODEL,
                "usage": {"prompt_tokens": 44, "completion_tokens": 12},
            },
        )

    return seen, httpx.MockTransport(respond)


@pytest.mark.asyncio
async def test_two_stages_dedup_seal_scope_accounting_and_single_use(tmp_path):
    seen, transport = mock_exchange()
    root = tmp_path / "study"
    async with httpx.AsyncClient(transport=transport) as http:
        saved = await study.search(http, root)
        assert saved["status"] == "pending_acceptance"
        assert not any(r[2] in seen for r in study.split("holdout"))
        assert saved["usage"]["requests"] == 61 and saved["acceptance_requests"] == 72
        assert saved["usage"]["edits"] == 1
        with pytest.raises(study.StopSearch):
            await study.accept(http, root, "different")
        assert len(seen) == 61
        result = await study.accept(http, root, digest(saved))
        assert result["reference_recovery"]["recovered"] == 1
        assert result["usage"]["requests"] == 72 and result["usage"]["edits"] == 0
        assert study.public(root)["acceptance"] == result
        with pytest.raises(FileExistsError):
            await study.accept(http, root, digest(saved))
        assert len(seen) == 133
        (root / "acceptance/answers.json").write_text("{}")
        with pytest.raises((KeyError, study.StopSearch)):
            study.public(root)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "regress", "status"),
    [(False, False, "no_change"), (True, True, "all_changed_regressed")],
)
async def test_stops_before_release_and_ignores_tampered_records(tmp_path, change, regress, status):
    seen, transport = mock_exchange(change=change, regress=regress)
    root = tmp_path / "closed"
    async with httpx.AsyncClient(transport=transport) as http:
        saved = await study.search(http, root)
        assert saved["status"] == status
        assert saved["acceptance_requests"] == 0
        with pytest.raises(study.StopSearch):
            await study.accept(http, root, digest(saved))
        assert len(seen) == saved["usage"]["requests"]
        assert not (root / "acceptance").exists()
        report = load(root / "frozen.json")
        report["status"] = "pending_acceptance"
        (root / "frozen.json").write_text(json.dumps(report))
        with pytest.raises(study.StopSearch):
            study.review(root)


@pytest.mark.asyncio
async def test_receipt_precedes_send_and_no_retry_on_failure(tmp_path):
    def error(request):
        assert (tmp_path / "once/search/attempt-001.json").is_file()
        raise httpx.ReadTimeout("fake")

    async with httpx.AsyncClient(transport=httpx.MockTransport(error)) as http:
        with pytest.raises(IncompleteRun):
            await study.search(http, tmp_path / "once")
        with pytest.raises(FileExistsError):
            await study.search(http, tmp_path / "once")
    assert not (tmp_path / "once/frozen.json").exists()
    assert len(list((tmp_path / "once/search").glob("attempt-*.json"))) == 1


@pytest.mark.asyncio
async def test_replay_binds_slot_and_exact_context_before_reusing_receipt():
    from unittest.mock import AsyncMock

    messages = [{"role": "user", "content": "original development packet"}]
    changed = [{"role": "user", "content": "new regression evidence"}]
    old = {
        "attempts": [
            {"slot": s, "messages": messages, "response": "recorded", "receipt_start": 0}
            for s in ("C1", "E3")
        ],
        "receipts": [
            {
                "request_hash": digest(messages),
                "response_hash": digest("recorded"),
                "input_tokens": 10,
                "output_tokens": 2,
            }
        ],
    }
    transport = AsyncMock()
    replay = study.ReplayEditor(transport, old)
    replay.history = [{"slot": "C1"}]
    result = await replay.chat(messages, tag="g05_edit", max_retries=1)
    assert result.content == "recorded" and replay.replayed == ["C1"]
    with pytest.raises(study.StopSearch):
        await replay.chat(changed, tag="g05_edit", max_retries=1)
    transport.chat.assert_not_awaited()
    replay.history.append({"slot": "E3"})
    await replay.chat(changed, tag="g05_edit", max_retries=1)
    transport.chat.assert_awaited_once_with(changed, tag="g05_edit", max_retries=1)
    old["attempts"][1]["response"] = "tampered"
    with pytest.raises(study.StopSearch):
        await replay.chat(messages, tag="g05_edit", max_retries=1)
