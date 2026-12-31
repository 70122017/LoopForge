"""P2 tests never open sockets or invoke a sandbox or model."""

import shutil
import socket
import subprocess
from pathlib import Path

import pytest

from packages.evaluation.agent_delivery import digest
from packages.evaluation.reliability import MODES, ValidationTool, instruction, public_checks
from packages.evaluation.skill_bundle import Bundle, encode, lines
from scripts import skill_gateway as gateway
from scripts.delivery_policy import MARKER, DeliveryPolicy, latest_read
from scripts.skill_eval import load
from scripts.skill_reliability import run
from scripts.skill_reliability_probe import verify
from scripts.skill_sandbox import Fixture

ROOT = Path(__file__).resolve().parents[2]
PACKS = ROOT / "examples/skill-packs"
BASE = ROOT / "docs/checkpoints/2026-12-28"
P1 = BASE / "skill-dimensions-01"
P2 = BASE / "skill-reliability-01"
PACK = PACKS / "fund-election"
JOB = "fund-election-opencode-without-info-04-attempt001"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network or subprocess")

    monkeypatch.setattr(socket, "socket", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)


def bind(mode="checked", pack=PACK):
    return DeliveryPolicy.bind(mode, Bundle(pack).tasks, (pack / "checks.yaml").read_text())


def call(name, uid, **kw):
    return {
        "role": "assistant",
        "tool_calls": [
            {
                "id": uid,
                "function": {"name": name, "arguments": encode({"filePath": "result.json", **kw})},
            }
        ],
    }


def trace(raw="{}", uid="a"):
    rows = raw.removesuffix("\n").split("\n")
    content = "\n".join(f"{i}: {line}" for i, line in enumerate(rows, 1))
    return [
        call("write", "w" + uid, content=raw),
        {"role": "tool", "tool_call_id": "w" + uid, "content": "written"},
        call("read", "r" + uid),
        {
            "role": "tool",
            "tool_call_id": "r" + uid,
            "content": f"<content>\n{content}\n\n(End of file - total {len(rows)} lines)\n</content>",
        },
    ]


def test_modes_and_feedback_after_correction(tmp_path):
    p = {"messages": trace()}
    assert not instruction("baseline") and instruction("checked").startswith(
        instruction("readback")
    )
    with pytest.raises(ValueError):
        instruction("other")
    for mode in MODES[:2]:
        policy = bind(mode)
        assert not policy.tools and policy.prepare(JOB, p) == (p, None)
    policy = bind()
    ledger = policy.ledger(tmp_path / "ledger", gateway.Limits(2, 100000))
    sent = []

    def reply(payload):
        sent.append(payload)
        return {"usage": {"prompt_tokens": 0, "completion_tokens": 0}}

    ledger.invoke(reply, "test", JOB, p)
    assert (
        MARKER not in p["messages"][-1]["content"] and MARKER in sent[0]["messages"][-1]["content"]
    )
    assert policy.feedback[0]["status"] == "flagged"
    raw = '{\n  "类别数":3\n}\n'
    p2 = {"messages": p["messages"] + trace(raw, "b")}
    ledger.invoke(reply, "test", JOB, p2)
    assert str(sent[1]).count(MARKER.strip()) == 1
    assert policy.feedback[1] == {
        "job": JOB,
        "request": 2,
        "status": "clear",
        "file_sha256": digest(raw),
        "issues": [],
    }
    assert next(lines(ledger.path))["reserved"] == gateway.PRICE.cost(
        len(encode(sent[0]).encode()) + 2048, gateway.MAX_OUT
    )


def test_ignore_stale_parallel_mismatched_and_partial_reads():
    w, done, rd, result = trace()
    parallel = {"role": "assistant", "tool_calls": w["tool_calls"] + rd["tool_calls"]}
    for seq in (
        [w, done],
        [parallel, done, result],
        [w, done, rd, {**result, "tool_call_id": "foreign"}],
        [*trace(), call("write", "new", content="{}")],
        [*trace(), result],
        [*trace(), call("read", "other", filePath="input/info-04/request.json")],
    ):
        assert latest_read(seq) is None
    for output in (
        "partial",
        result["content"].replace("1: ", "2: "),
        trace('{"x":0}')[-1]["content"],
    ):
        msgs = [w, done, rd, {**result, "content": output}]
        _, verdict = bind().prepare(JOB, {"messages": msgs})
        assert verdict["status"] == "unverified" and "file_sha256" not in verdict
    assert latest_read([w, done, call("read", "ra", offset=2), result]) == (3, None)


@pytest.mark.parametrize(
    "raw",
    [
        "{}",
        '"x"',
        '{"类别数":NaN}',
        '{"类别数":1e999}',
        '{"类别数":1.0}',
        '{"类别数":true}',
        '{"类别数":1,"类别数":2}',
        '{"类别数":-1}',
        '{"类别数":1,"extra":1}',
        '{"类别数":[]}',
        " " * 4097,
    ],
)
def test_strict_contract(raw):
    assert bind().tools["info-04"].inspect(raw)["status"] == "flagged"


def test_rules_never_consult_grades_or_skill(tmp_path):
    new = tmp_path / "copy"
    shutil.copytree(PACK, new)
    rows = list(lines(PACK / "dataset.jsonl"))
    for row in rows:
        row.update(expected={"hidden": "SENTINEL"}, should_trigger=not row["should_trigger"])
    (new / "dataset.jsonl").write_text("".join(encode(row) + "\n" for row in rows))
    (new / "SKILL.md").write_text((PACK / "SKILL.md").read_text() + "SENTINEL")
    policy = bind(pack=new)
    assert policy.tools == bind().tools and "SENTINEL" not in repr(policy.tools)
    # Semantically wrong but schema-valid counts must not be silently replaced by gold.
    assert policy.tools["info-04"].inspect('{"类别数":123}')["status"] == "clear"
    assert (
        policy.tools["reg-02"].inspect('{"登记结果":"下期生效","本期方式":"再投资"}')["status"]
        == "flagged"
    )
    p = public_checks("- fields: {abc: {type: integer}}")
    assert ValidationTool.bind(p + p, "abc", {}).inspect('{"abc":true}')["status"] == "format_only"
    with pytest.raises(ValueError, match="inline"):
        public_checks("- fields: {abc: {$ref: 'https://example.invalid'}}")
    with pytest.raises(ValueError):
        public_checks("- fields: {abc: {}, abc: {}}")
    with pytest.raises(ValueError, match="local data"):
        DeliveryPolicy.bind("checked", {}, "- fields: {abc: {description: '/Users/private'}}")


@pytest.mark.parametrize(
    "name,n,correct,alert,readback",
    [("rental", 32, 17, 14, 0), ("airing", 32, 22, 4, 0), ("fund-election", 8, 4, 4, 8)],
)
def test_replay(name, n, correct, alert, readback, tmp_path):
    src = (
        {"history": BASE / "harness-matrix-02"}
        if name != "fund-election"
        else {"simulated": BASE / "skill-packs-01" / name}
    )
    out = tmp_path / name
    s = run(PACKS / name, out, reference=P1 / name, **src)
    assert s["observed_effect"] is None and s["model_requests"] == 0
    c = s["total"]
    assert (c["files"], c["correct"], c["verified_readback"]) == (n, correct, readback)
    assert (c["flagged_wrong"], c["false_alert"], c["missed_wrong"], c["format_only"]) == (
        alert,
        0,
        n - correct - alert,
        0,
    )
    old = {r["subject_sha"]: r for r in lines(P1 / name / "evidence.jsonl") if r["execution"]}
    bundle = Bundle(PACKS / name)
    policy = bind(pack=PACKS / name)
    for row in lines(out / "trials.jsonl"):
        original = old.pop(row["subject_sha"])
        assert row["check"]["file_sha256"] == digest(original["answer"])
        assert row["fields"] == original["grade"]["fields"]
        assert row["passed"] is original["grade"]["passed"]
        # Replay the gateway envelope on each archived file, without claiming an actual read.
        key = row["key"]
        arm = "with" if key["candidate"] == "D" else "without"
        job = f"{bundle.name}-opencode-{arm}-{key['case']}-attempt{key['repeat']:03}"
        _, feedback = policy.prepare(job, {"messages": trace(original["answer"])})
        assert feedback == row["check"]
        if row["reply_status"] == "invalid_file":
            assert row["outcome"] == "flagged_wrong"
    assert not old
    for file in out.iterdir():
        assert file.read_bytes() == (P2 / name / file.name).read_bytes()


def test_reference_mismatch_fails_closed(tmp_path):
    ref = tmp_path / "ref"
    shutil.copytree(P1 / PACK.name, ref)
    (ref / "evidence.jsonl").write_text("")
    out = tmp_path / "report"
    with pytest.raises(ValueError, match="P1 report mismatch"):
        run(PACK, out, reference=ref, simulated=BASE / "skill-packs-01" / PACK.name)
    assert not load(out / "integrity.json")["complete"]
    assert not (out / "summary.json").exists()


@pytest.mark.parametrize("mode", MODES)
def test_scripted_trajectories(mode):
    folder = P2 / "scripted" / mode
    report = load(folder / "probe.json")
    data = load(folder / "agent.json")
    replies = load(folder / "replies.json")
    policy = bind(mode)
    policy.feedback = [f for t in report["trials"] for f in t["feedback"]]
    fixtures = {r["case"]: Fixture.model_validate(r) for r in lines(PACK / "fixture.jsonl")}
    assert verify(Bundle(PACK), fixtures, data, replies, policy) == report
    assert len(policy.feedback) == (16 if mode == "checked" else 0)
    if mode == "checked":
        assert sum(f["status"] == "flagged" for f in policy.feedback) == 12
        first = next(iter(replies.values()))["read_digests"]
        index = next(iter(first))
        checksum = first[index]
        first[index] = "different"
        with pytest.raises(ValueError):
            verify(Bundle(PACK), fixtures, data, replies, policy)
        first[index] = checksum
        policy.feedback[0]["request"] += 1
    else:
        data["records"][0]["events"][0]["allowed"] = False
    with pytest.raises(ValueError):
        verify(Bundle(PACK), fixtures, data, replies, policy)
