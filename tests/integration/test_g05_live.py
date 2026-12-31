"""No credentials or network. Use artificial V/T labels even in the transport double."""

import json
from shutil import copyfile

import httpx
import pytest

from packages.benchmark import g05_live as trial
from packages.benchmark.materials import canonical, digest, load


@pytest.fixture(autouse=True)
def rehearsal(tmp_path_factory, monkeypatch):
    folder = tmp_path_factory.mktemp("g05-inputs")
    for name in ("D.json", "D-keys.json", "V.json", "V-keys.json"):
        copyfile(trial.DATA / name, folder / name)
    rows = [
        {
            "id": f"T{i:02}",
            "source": f"T-fixture-{i}",
            "event": f"fixture-{i}",
            "question": f"演练工单 {i}，批数 1。",
        }
        for i in range(1, 25)
    ]
    (folder / "T.json").write_text(canonical(rows))
    monkeypatch.setitem(trial.HASHES, "T.json", digest(rows))
    monkeypatch.setattr(trial, "DATA", folder)


def double(monkeypatch, block=False):
    original = trial.checked
    questions = {s: {r["question"] for r in original(s + ".json")} for s in trial.CAPS}

    def checked(name):
        if name in ("V-keys.json", "T-keys.json"):
            return {r["id"]: {"route": "desk", "count": 1} for r in original(name[0] + ".json")}
        return original(name)

    monkeypatch.setattr(trial, "checked", checked)
    calls = []

    def respond(request):
        assert str(request.url) == trial.ENDPOINT and "authorization" not in request.headers
        body = json.loads(request.content)
        system, user = [m["content"] for m in body["messages"]]
        calls.append(body)
        if user in questions["D"]:
            attrs = json.loads(user)
            op = attrs["事项"]
            if attrs["状态"] == "已撤回":
                route = "close"
            elif system == trial.TASK.render(trial.FAULT) and op in ("收款户变更", "派息查账"):
                route = "register" if op == "收款户变更" else "reconcile"
            elif attrs["重复预警"] == "待排查":
                route = "risk"
            elif (
                "测试补丁" in system
                and op == "收款户变更"
                and attrs["正本"] == "核验通过"
                and attrs["复核"] == "双人完成"
            ):
                route = "register"
            else:
                route = "desk"
            result = {"route": route, "count": attrs["批数"]}
        elif user in questions["V"] | questions["T"]:
            assert system.startswith(trial.TASK.prefix) and "expected" not in system
            result = {"route": "desk", "count": 2 if block and "测试补丁" in system else 1}
        else:
            packet = json.loads(user)
            assert {c["question"] for c in packet["cases"]} == questions["D"]
            assert not any(q in user for q in questions["V"] | questions["T"])
            if system == trial.ANALYZE:
                result = {"analysis": "测试分析"}
            elif system == trial.HYPOTHESES:
                result = {"rules": []}
            elif "测试补丁" in packet["editable_region"]:
                result = {"action": "no_change", "reason": "停止"}
            else:
                result = {
                    "action": "patch",
                    "parent_hash": packet["parent_hash"],
                    "find": "其余交受理台。",
                    "replace": "测试补丁。其余交受理台。",
                    "prediction": "测试",
                    "evidence_ids": ["D09", "D11"],
                    "preserve_ids": ["D01"],
                }
        return httpx.Response(
            200,
            json={
                "model": trial.MODEL,
                "choices": [{"message": {"content": canonical(result)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30},
            },
        )

    return calls, httpx.MockTransport(respond)


@pytest.mark.asyncio
@pytest.mark.parametrize("block", [True, False])
async def test_frozen_cohort_and_replay(tmp_path, monkeypatch, block):
    calls, transport = double(monkeypatch, block)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await trial.conduct(tmp_path, client)
    assert ("T" in result) is not block
    assert result["counts"]["V"] == 24
    assert result["counts"].get("T", 0) == (0 if block else 48)
    assert result["usage"]["requests"] == len(calls)
    assert result["methods"]["B"]["dev"] == {"P0": 8, "E1": 10, "E3": 10, "R3": 10}
    assert result["methods"]["C"]["outcome"] == "unchanged"
    assert (
        result["methods"]["B2"]["standalone_D"]["requests"]
        > result["methods"]["B2"]["physical"]["requests"]
    )
    assert digest(await trial.conduct(tmp_path)) == digest(result)
    path = tmp_path / "receipt-001.json"
    path.write_text(canonical({**load(path), "content": "modified"}))
    with pytest.raises(trial.StopSearch):
        await trial.conduct(tmp_path)


@pytest.mark.asyncio
async def test_cap_and_no_retry(tmp_path, monkeypatch):
    wire = trial.Wire(tmp_path, object())
    wire.spent = trial.MICRO - 1
    with pytest.raises(trial.StopSearch, match="CNY"):
        await wire.batch("D", "shared", "g05_answer", [trial.messages("a", "b")])
    assert not list(tmp_path.iterdir())
    wire = trial.Wire(tmp_path, object())
    wire.counts["D"] = trial.CAPS["D"]
    with pytest.raises(trial.StopSearch, match="call cap"):
        await wire.batch("D", "shared", "g05_answer", [trial.messages("a", "b")])
    calls = []

    def failed(req):
        assert (tmp_path / "attempt-001.json").exists()
        calls.append(req)
        return httpx.Response(429)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failed)) as client:
        wire = trial.Wire(tmp_path, client)
        for _ in range(2):
            with pytest.raises(trial.StopSearch):
                await wire.batch("D", "shared", "g05_answer", [trial.messages("a", "b")])
    assert len(calls) == 1


def test_default_preview_and_exact_opt_in(capsys):
    trial.main([])
    assert json.loads(capsys.readouterr().out)["external_requests"] == 0
    with pytest.raises(SystemExit):
        trial.main(["--live", "wrong"])
    with pytest.raises(SystemExit):
        trial.main(["--live", "wrong", "--confirm-589-requests-2-cny"])


def test_archived_diagnosis_uses_developer_feedback_only():
    from packages.benchmark.g05_live_audit import ARCHIVE, audit, dev_projection

    data = load(ARCHIVE)
    report = audit(data)
    assert report == data["diagnosis"]
    assert set(report["schema_errors_by_request"]) == {"66", "67", "68", "69", "70", "76"}
    projected = report["posthoc_D_only"]
    assert projected["tested"] == 50
    assert {r["rule"]["to"]: r["fixed"] for r in projected["trials"]} == {
        "register": ["D09", "D11"],
        "reconcile": ["D07", "D10"],
    }
    assert all(not r["lost"] and r["reason"] == "selected" for r in projected["trials"])
    data["receipts"][0]["content"] = "changed"
    with pytest.raises(trial.StopSearch, match="receipts"):
        audit(data)
    data["initial_feedback"]["cases"][0]["id"] = "V01"
    with pytest.raises(trial.StopSearch, match="development"):
        dev_projection(data["initial_feedback"])


def test_archived_validation_rescores_by_request_hash():
    from packages.benchmark.g05_live_audit import ARCHIVE

    data = load(ARCHIVE)
    result = data["result"]
    receipts = data["receipts"]
    assert result["status"] == "all_changed_regressed_on_V"
    assert not any(r["stage"] == "T" for r in receipts)
    answers = {r["body"]: r["content"] for r in receipts if r["stage"] == "V"}
    assert len(answers) == 24
    versions = {}
    for text in set(data["frozen"]["texts"].values()):
        rows = {}
        for row, expected in trial.partition("V"):
            body = {**data["protocol"]["target"], "messages": trial.messages(text, row["question"])}
            rows[row["id"]] = trial.grade(answers.pop(digest(body)), expected)
        version = trial.Version("", text, rows)
        versions[version.key] = version
    assert not answers and len(versions) == 2
    base = versions[result["versions"]["P0"]]
    for label, key in result["versions"].items():
        assert versions[key].correct == result["V"]["correct"][label]
        if label != "P0":
            actual = trial.compare(base, versions[key], trial.TASK.critical)
            assert actual == result["V"]["vs_original"][label]["delta"]
