import json
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.benchmark import finqa_g04 as cli
from packages.benchmark import finqa_g04_data as data
from packages.benchmark.finqa_g04_transport import Client, schedule_for
from packages.benchmark.materials import digest, load
from packages.optimizers.search_value import Case


def cases(part, start, count):
    return [
        Case(i, part, f"firm-{i}", f"{part}-case-{i}-end", "1") for i in range(start, start + count)
    ]


TRAIN = cases("train", 1, 18)
VAL = cases("validation", 19, 12)
LOCKED = cases("locked_test", 31, 26)


@pytest.fixture
def cohort(tmp_path, monkeypatch):
    manifest = load(data.MANIFEST)
    for part, rows in (("train", TRAIN), ("validation", VAL), ("locked_test", LOCKED)):
        manifest[part] = [digest(asdict(c)) for c in rows]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    monkeypatch.setattr(data, "MANIFEST", path)
    monkeypatch.setattr(data, "MANIFEST_SHA", digest(manifest))
    return tmp_path / "cohort"


class Provider:
    def __init__(self, *, perfect=False):
        self.perfect = perfect
        self.requests = []

    def __call__(self, request):
        assert str(request.url) == data.pilot.ENDPOINT
        payload = json.loads(request.content)
        self.requests.append(payload)
        messages = payload.pop("messages")
        if "response_format" in payload:
            assert payload == data.TARGET
            ok = self.perfect or messages[0]["content"] != data.pilot.RULE
            output = json.dumps({"answer": int(ok), "expression": "2 - 1"})
        else:
            assert payload == data.EDIT
            assert all(c.question not in str(messages) for c in VAL + LOCKED)
            output = "direct" if messages[0]["content"] == data.EDITOR else "```\ngepa\n```"
        return httpx.Response(
            200,
            json={
                "model": data.pilot.MODEL,
                "choices": [{"finish_reason": "stop", "message": {"content": output}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 10,
                    "prompt_cache_hit_tokens": 10,
                },
            },
        )


def test_manifest_and_evidence_are_public_metadata_only():
    manifest = load(data.MANIFEST)
    assert digest(manifest) == data.MANIFEST_SHA
    assert manifest["settings"] == data.settings()
    hashes = [value for k in ("train", "validation", "locked_test") for value in manifest[k]]
    assert len(set(hashes)) == 56 and all(len(h) == 64 for h in hashes)
    assert manifest["audit"]["selected"] == {"both": 1, "multi": 9, "mixed": 16}
    assert sum(manifest["audit"]["excluded"].values()) + 26 == manifest["audit"]["source"]


def test_cli_never_resolves_credentials_on_preview_or_mismatched_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "ROOT", tmp_path / "never-created")
    monkeypatch.setattr(data.pilot, "credentials", lambda: pytest.fail("unexpected credential"))
    monkeypatch.setattr(data, "verified", lambda **kwargs: (TRAIN, VAL, []))
    monkeypatch.setattr(
        data,
        "job",
        lambda *args: type("Body", (), {"test_llm": type("LLM", (), {"model_name": "dry"})}),
    )
    cli.main([])
    for args in (
        ["--live-search"],
        ["--release-once", "bad"],
        ["--confirm-221-requests-2-cny"],
        ["--confirm-78-requests-2-cny"],
        ["--release-once", "test", "--confirm-78-requests-2-cny", "--confirm-104-requests-2-cny"],
        ["--live-search", "--confirm-104-requests-2-cny"],
        ["--release-once", "bad", "--confirm-104-requests-2-cny"],
    ):
        with pytest.raises(SystemExit):
            cli.main(args)
    assert not data.ROOT.exists()


def test_smaller_acceptance_cap_rejects_before_release(monkeypatch, tmp_path):
    monkeypatch.setattr(data, "ROOT", tmp_path)
    (tmp_path / "seal.json").touch()
    saved = {"status": "pending_acceptance", "acceptance_requests": 104}
    monkeypatch.setattr(cli, "review", lambda _: (saved, "frozen"))
    monkeypatch.setattr(data, "verified", lambda **kw: pytest.fail("premature release"))
    with pytest.raises(SystemExit, match="超过本次确认上限"):
        cli.main(["--release-once", "frozen", "--confirm-78-requests-2-cny"])
    assert not (tmp_path / "acceptance").exists()


@pytest.mark.asyncio
async def test_search_freezes_once_reconciles_and_separately_releases(cohort):
    pytest.importorskip("gepa")
    root = cohort
    provider = Provider()
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        result = await cli.search(root, http, TRAIN, VAL)
        saved, seal = cli.review(root)
        assert result["freeze_sha256"] == seal
        assert saved["versions"] == {
            "P0": data.pilot.RULE,
            "S": "direct",
            "G1": "gepa",
            "GK": "gepa",
        }
        assert result["usage"]["total"]["requests"] == len(provider.requests) <= 221
        assert result["usage"]["standalone"]["S"]["requests"] == 43
        assert result["usage"]["direct_exclusive"]["requests"] == 31
        assert result["usage"]["extra_after_first"]["requests"] > 0
        assert result["validation"]["GK"]["net_without_disputed"] == 11
        assert not result["extra_search_changed_delivery"]
        assert saved["acceptance_requests"] == 78
        assert not (root / "acceptance").exists()
        assert not any(c.question in str(provider.requests) for c in LOCKED)
        with pytest.raises(FileExistsError):
            await cli.search(root, http, TRAIN, VAL)
        with pytest.raises(ValueError, match="fingerprint"):
            await cli.accept(root, http, "wrong", LOCKED)
        assert not (root / "acceptance").exists()
        with pytest.raises(ValueError, match="顺序或答案"):
            await cli.accept(root, http, seal, [replace(LOCKED[0], reference="2"), *LOCKED[1:]])
        with pytest.raises(ValueError, match="顺序或答案"):
            await cli.accept(root, http, seal, list(reversed(LOCKED)))
        total = len(provider.requests)
        gate = await cli.accept(root, http, seal, LOCKED)
        assert gate["usage"]["requests"] == len(provider.requests) - total == 78
        assert gate["by_arm"]["GK"]["shared_with"] == "G1"
        assert gate["by_arm"]["P0"]["correct"] == 0
        assert all(item["expression_diagnostic"] == [True] * 26 for item in gate["by_arm"].values())
        audited = cli.report(root)
        assert audited["acceptance"] == gate and audited["locked_executions"] == 78
        assert audited["status"] == "acceptance_complete"
        assert audited["external_requests"] == 0
        assert gate["pairs"]["GK-G1"]["fixed"] == 0
        assert gate["pairs"]["S-P0"]["fixed"] == 26
        with pytest.raises(ValueError, match="already attempted"):
            await cli.accept(root, http, seal, LOCKED)
        assert len(provider.requests) == total + 78
    for file in root.rglob("*"):
        if file.is_file():
            text = file.read_text()
            assert "locked_test-case" not in text and "validation-case" not in text


def test_expression_diagnostic_does_not_replace_answer_and_handles_missing_or_invalid_math():
    assert cli.expression_diagnostic('{"answer":1,"expression":"2 + 2"}', "1") is False
    assert cli.expression_diagnostic('{"answer":1,"expression":"1 / 0"}', "1") is None
    assert cli.expression_diagnostic('{"answer":1}', "1") is None
    assert cli.expression_diagnostic("malformed", "1") is None


@pytest.mark.asyncio
async def test_all_correct_never_consumes_new_cases(cohort):
    pytest.importorskip("gepa")
    root = cohort
    provider = Provider(perfect=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        result = await cli.search(root, http, TRAIN, VAL)
        assert result["status"] == "no_change" and result["acceptance_requests"] == 0
        with pytest.raises(ValueError, match="identical"):
            await cli.accept(root, http, result["freeze_sha256"], LOCKED)
    assert not (root / "acceptance").exists()


@pytest.mark.asyncio
async def test_tampering_or_interrupted_release_never_restarts(cohort):
    pytest.importorskip("gepa")
    root = cohort
    async with httpx.AsyncClient(transport=httpx.MockTransport(Provider())) as http:
        result = await cli.search(root, http, TRAIN, VAL)
    seal = result["freeze_sha256"]
    for path in (root / "frozen.json", root / "usage.jsonl", root / "attempt-001.json"):
        original = path.read_bytes()
        path.write_text(path.read_text().replace('"GK"', '"OTHER"', 1))
        with pytest.raises(ValueError):
            cli.acceptance_plan(root, seal, LOCKED)
        path.write_bytes(original)
    send = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        with pytest.raises(cli.StopSearch):
            await cli.accept(root, http, seal, LOCKED)
        with pytest.raises(ValueError, match="already attempted"):
            await cli.accept(root, http, seal, LOCKED)
        send.assert_awaited_once()
    assert (root / "acceptance/attempt-001.json").is_file()
    assert not (root / "acceptance/result.json").exists()
    assert cli.report(root)["status"] == "acceptance_incomplete"


@pytest.mark.parametrize(
    "fault", ["time", "tokens", "requests", "role", "cny", "validation", "unknown", "schedule"]
)
@pytest.mark.asyncio
async def test_scope_and_budget_refuse_before_send(tmp_path, fault):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("network"))
    ) as http:
        client = Client(http, tmp_path, train=TRAIN, validation=VAL)
        if fault == "time":
            client.meter.deadline = 0
        if fault == "tokens":
            client.meter.tokens = 2_000_000
        if fault == "requests":
            client.meter.limit_calls = 0
        if fault == "cny":
            client.meter.limit_micro_cny = 1
        if fault == "role":
            client.stage = "direct"
            client.meter.calls["S", "target"] = 30
        if fault == "schedule":
            schedule = schedule_for(dict.fromkeys(cli.ARMS, "prompt"), LOCKED)
            client = Client(http, tmp_path, schedule=schedule)
        with pytest.raises(cli.StopSearch):
            if fault == "validation":
                await client.chat(
                    [{"role": "user", "content": VAL[0].question}], tag="gepa_reflect"
                )
            else:
                await client.answer(
                    "p", LOCKED[0].question if fault == "unknown" else VAL[0].question
                )
        assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_preflight_rejects_incomplete_cohort_budget_before_claim(cohort, monkeypatch):
    pytest.importorskip("gepa")
    async with httpx.AsyncClient(transport=httpx.MockTransport(Provider())) as http:
        result = await cli.search(cohort, http, TRAIN, VAL)
    from packages.benchmark.finqa_g04_transport import target

    monkeypatch.setattr(cli, "target", lambda p, q: target(p + "a" * 25000, q))
    with pytest.raises(ValueError, match="insufficient budget"):
        cli.acceptance_plan(cohort, result["freeze_sha256"], LOCKED)
    assert not (cohort / "acceptance").exists()


@pytest.mark.asyncio
async def test_failed_search_leaves_attempt_without_freeze(cohort):
    pytest.importorskip("gepa")
    send = AsyncMock(return_value=httpx.Response(200, json={"choices": []}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        with pytest.raises(cli.StopSearch):
            await cli.search(cohort, http, TRAIN, VAL)
        with pytest.raises(FileExistsError):
            await cli.search(cohort, http, TRAIN, VAL)
        send.assert_awaited_once()
    assert (cohort / "attempt-001.json").exists()
    assert not (cohort / "seal.json").exists()
