"""Pi and OpenCode use the same offline scoring and queue, never a model provider."""

import json
import os
import shutil

import pytest

from apps.api.app import models as m
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from packages.evaluation.skill_bundle import Bundle, encode
from scripts import pi_eval, pi_sandbox, skill_dimensions
from tests.integration.test_evaluation_dispatch import dbsite as sandbox_fixture
from tests.integration.test_evaluation_jobs import PACK, PREVIEW, START, request_body
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture
dbsite = sandbox_fixture
PROOF = ar.ROOT / "docs/checkpoints/2026-12-29/evaluation-agents"
FUND = PROOF / "fund"
URL = "/api/runs/1/evaluation"
SCHEDULE = "/api/evaluations/regressions"


def preview(c, *, paired=False):
    body = request_body("simulation")
    if paired:
        body["files"]["SKILL.v2.md"] = body["files"]["SKILL.md"] + "\n检查交付文件。"
    meta = c.post(PREVIEW, json={**body, "agent": "pi"})
    assert meta.status_code == 200, meta.text
    return meta.json()


def submit(c, meta):
    reply = c.post(
        START,
        json={
            "plan_id": meta["plan_id"],
            "seal": meta["seal"],
            "evidence_jsonl": (PACK / "fixture.jsonl").read_text(),
        },
    )
    assert reply.status_code == 202, reply.text


def test_agent_seal_and_modes(site):
    c, factory = site
    original = c.post(PREVIEW, json=request_body("simulation")).json()
    pi = preview(c)
    assert original["preview"]["framework"]["opencode"] == "1.19.5"
    assert pi["preview"]["framework"] == {
        "skillevaluator": "1.5.0",
        "harbor": "0.27.0",
        "pi": "1.10.0",
    }
    assert pi["preview"]["variants"]["D"]["tools"] == ["read", "write"]
    assert pi["preview"]["plan_sha"] != original["preview"]["plan_sha"]
    assert pi["seal"] != original["seal"]
    assert pi["template"] == original["template"]
    both = preview(c, paired=True)
    assert both["preview"]["permissions"]["skill"] == ["V1", "V2"]
    assert both["preview"]["framework"] == pi["preview"]["framework"]
    with factory() as db:
        job = db.get(m.EvaluationPlan, pi["plan_id"])
        job.snapshot = {**job.snapshot, "spec": {**job.snapshot["spec"], "agent": "opencode"}}
        db.commit()
    assert (
        c.post(
            START, json={"plan_id": pi["plan_id"], "seal": pi["seal"], "evidence_jsonl": ""}
        ).status_code
        == 409
    )


@pytest.mark.parametrize(
    "mode,agent",
    [
        ("imported", "pi"),
        ("deepseek", "unknown"),
        ("simulation", "custom"),
        ("simulation", "/bin/sh"),
    ],
)
def test_invalid_agent(site, mode, agent):
    c, factory = site
    body = {**request_body(mode), "agent": agent}
    if mode == "deepseek":
        body["budget"] = {"requests": 100, "micro_cny": 1000}
    assert c.post(PREVIEW, json=body).status_code == 422
    with factory() as db:
        assert not db.query(m.EvaluationPlan).count()


def test_pi_replay_and_schedule(site, monkeypatch):
    c, factory = site

    def replay(pack, out, fixture, *, agent):
        assert agent == "pi"
        shutil.copytree(FUND, out)

    monkeypatch.setattr(worker.versions.jobs, "simulate", replay)
    meta = preview(c)
    submit(c, meta)
    assert worker.work_once(factory) == "completed"
    assert c.get(URL + "/progress").json()["framework"]["pi"] == pi_sandbox.VERSION
    src = c.get(SCHEDULE + "/source/1").json()
    assert src["framework"] == meta["preview"]["framework"]
    schedule = c.post(
        SCHEDULE + "/source/1",
        json={"interval_minutes": 60, "immediate": True, "baseline_sha": src["baseline_sha"]},
    )
    assert schedule.status_code == 201
    assert worker.work_once(factory) == "completed"
    check = c.get(SCHEDULE + "/1/history").json()["entry"]["comparison"]
    assert check["metrics"]["comparable"] == 16 and not check["changes"]
    for i in (1, 2):
        published = c.get(f"/api/runs/{i}/evaluation/export").json()
        assert published["report"]["framework"] == src["framework"]
        assert published["report"]["offline"] == {"micro_cny": 0, "external_calls": 0}
        files = [t for t in published["trials"] if t["execution"]]
        assert len(files) == 8
        assert all(t["execution"]["readback"] == "verified" for t in files)
        assert sum(bool((t["route"] or {}).get("loads")) for t in files) == 2
        assert not any(x in encode(published) for x in ["/private/", "/Users/", '"expected":'])
    with factory() as db:
        assert not db.query(m.EvaluationCharge).count()


def test_pi_prevents_mislabeled_evidence(tmp_path):
    shutil.copytree(FUND, tmp_path / "run")
    bundle = Bundle(PACK)
    fixture = PACK / "fixture.jsonl"
    with pytest.raises(ValueError, match="plan mismatch"):
        skill_dimensions.simulation(bundle, tmp_path / "run", fixture)
    path = tmp_path / "run/agent.json"
    data = json.loads(path.read_text())
    data["agent"] = {"pi": "other"}
    path.write_text(encode(data))
    with pytest.raises(ValueError, match="wrong runtime"):
        pi_eval.replay(bundle, tmp_path / "run", fixture)


def test_pi_requires_actual_full_skill_read():
    job = "pack-pi-with-one-attempt001"
    base = f"/private/tmp/offline/_harbor-jobs/{job}/one__test/local-environment"
    path = base + "/home/.agents/skills/pack/SKILL.md"
    document = "test document"

    def extract(text, *, args=None, failed=False):
        args = args or {"path": path}

        def message(part, stop):
            return {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "harbor-endpoint",
                    "model": "deepseek-flash",
                    "stopReason": stop,
                    "content": [part],
                },
            }

        rows = [
            {"type": "session", "cwd": base + "/workspace"},
            message({"type": "toolCall", "name": "read", "id": "1", "arguments": args}, "toolUse"),
            {"type": "tool_execution_start", "toolCallId": "1", "args": args, "toolName": "read"},
            {
                "type": "tool_execution_end",
                "toolCallId": "1",
                "toolName": "read",
                "isError": failed,
                "result": {"content": [{"type": "text", "text": text}]},
            },
            message({"type": "text", "text": "{}"}, "stop"),
            {"type": "agent_settled", "aborted": False},
        ]
        return pi_sandbox.trace(
            "\n".join(map(encode, rows)).encode(), job, "pack", "one", document, "{}"
        )

    ev, reply = extract(document)
    assert ev[0]["body_verified"] and reply["actions"] == [["skill", 1]]
    with pytest.raises(ValueError):
        extract("test")
    with pytest.raises(ValueError):
        extract(document, failed=True)
    with pytest.raises(ValueError):
        extract(document, args={"path": path, "limit": 1})
    with pytest.raises(ValueError):
        extract(document, args={"path": "SKILL.md"})


@pytest.mark.skipif(os.getenv("LOOPFORGE_LOCAL_SANDBOX_TEST") != "1", reason="local Harbor and Pi")
def test_two_pi_versions(dbsite):
    c, f = dbsite
    body = request_body("simulation")
    body.pop("project_id")
    body["files"]["dataset.jsonl"] = body["files"]["dataset.jsonl"].splitlines()[0]
    body["files"]["SKILL.v2.md"] = body["files"]["SKILL.md"] + "\n核对输入。"
    meta = c.post(PREVIEW, json={**body, "new_project": "pi", "agent": "pi"}).json()
    row = json.loads((PACK / "fixture.jsonl").read_text().splitlines()[0])
    fixture = "\n".join(
        encode({**r, **row, "answer": row["answer"] if r["candidate"] == "V1" else "{}"})
        for r in meta["template"]
    )
    assert (
        c.post(
            START,
            json={"plan_id": meta["plan_id"], "seal": meta["seal"], "evidence_jsonl": fixture},
        ).status_code
        == 202
    )
    assert worker.work_once(f) == "completed", c.get(URL + "/progress").text
    data = c.get(URL + "/export").json()
    assert data["report"]["framework"]["pi"] == "1.10.0"
    assert data["report"]["offline"] == {"external_calls": 0, "micro_cny": 0, "control_files": 2}
    assert data["comparisons"][0]["metrics"]["harmed"] == 1
    assert len(data["trials"]) == 2 and all(t["route"]["loads"] == 1 for t in data["trials"])


def test_cold_receipt_same_script_across_frameworks():
    old = ar.ROOT / "docs/checkpoints/2026-12-28/evaluation-jobs-v2/simulation/export.json"
    oc = json.loads(old.read_text())
    pi = json.loads((PROOF / "cold/export.json").read_text())
    assert oc["report"]["framework"]["opencode"] == "1.19.5"
    assert pi["report"]["framework"]["pi"] == pi_sandbox.VERSION
    assert pi["report"]["seal"] != oc["report"]["seal"]
    assert len(pi["trials"]) == len(oc["trials"]) == 32
    for field in ("overall", "skill_sha", "offline", "offline_file_checks"):
        assert pi["report"][field] == oc["report"][field]

    def by_slot(data):
        return {
            encode(row["key"]): {
                k: v for k, v in row.items() if k not in {"trial_id", "trace", "call_numbers"}
            }
            for row in data["trials"]
        }

    assert len(by_slot(pi)) == 32 and by_slot(pi) == by_slot(oc)
    assert sum(row["execution"] is not None for row in pi["trials"]) == 16
    assert pi["report"]["overall"]["D"]["routing"]["missed"] == 2
    assert pi["report"]["overall"]["D"]["routing"]["false_trigger"] == 2
    assert not any(s in encode(pi) for s in ('"expected":', "/Users/", "/private/", "api_key"))


def test_missing_pi_cannot_fall_back(site, monkeypatch):
    c, factory = site
    submit(c, preview(c))
    monkeypatch.setattr(pi_sandbox.shutil, "which", lambda tool: None)
    assert worker.work_once(factory) == "failed"
    assert c.get(URL + "/progress").json()["reason"] == "sandbox_unavailable"
    assert c.get(URL).status_code == 409
    with factory() as db:
        assert not db.query(m.EvaluationCharge).count()


def test_pi_rejects_wrong_task_and_unknown_tools():
    from types import SimpleNamespace

    from scripts import skill_gateway
    from scripts.skill_sandbox import Fixture

    job = "pack-pi-without-one-attempt001"
    root = "/private/tmp/isolated"
    base = f"{root}/_harbor-jobs/{job}/one__test/local-environment"
    server = SimpleNamespace(
        root=root,
        skill="pack",
        job_pattern=skill_gateway.job_pattern([job]),
        jobs={job: ("one", False)},
        fixtures={"one": Fixture(case="one", load_skill=True, answer="{}")},
    )
    body = {
        "messages": [
            {
                "content": f"You are a coding assistant running inside pi, test\n<cwd>\n{base}/workspace\n</cwd>"
            },
            {"content": "input/one/request.json"},
        ],
        "tools": [{"function": {"name": name}} for name in ("read", "write")],
    }
    key, result = pi_sandbox.script(body, server)
    assert key == job and "input/one/request.json" in encode(result)
    body["messages"][0]["content"] = body["messages"][0]["content"].replace(
        root, "/private/tmp/other"
    )
    with pytest.raises(ValueError):
        pi_sandbox.script(body, server)
    body["messages"][0]["content"] = body["messages"][0]["content"].replace(
        "/private/tmp/other", root
    )
    body["tools"].append({"function": {"name": "bash"}})
    with pytest.raises(ValueError):
        pi_sandbox.script(body, server)
