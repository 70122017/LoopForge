"""V1.3. Exercise the original site's queue, archive, export and per-trial routes offline."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from apps.api.app import models as m
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import TrialKey
from scripts.agent_execution import prepare
from scripts.agent_execution_report import replay as rescore
from scripts.agent_execution_report import verified
from tests.integration import test_evaluation_access as access
from tests.integration.test_evaluation_jobs import PREVIEW, START

site = access.site
team = access.team
PACK = ar.ROOT / "examples/agent-execution"
CAPTURE = ar.ROOT / "docs/checkpoints/2026-12-31/agent-execution-01"
LIBRARY = CAPTURE.with_name("agent-execution-02")
ARCHIVE = "/api/runs/p3-agent-execution-01/evaluation"
POPEN = subprocess.Popen


def request_pack(business="library-transfer"):
    return {
        "project_id": 1,
        "mode": "agent_execution",
        "name": "离线交付核查",
        "agent": "opencode",
        "files": {f: (PACK / business / f).read_text() for f in jobs.AGENT_FILES},
    }


def queue(client, business="library-transfer"):
    r = client.post(PREVIEW, json=request_pack(business))
    assert r.status_code == 200, r.text[:300]
    preview = r.json()
    ctx = preview["preview"]
    assert preview["template"] == []
    assert ctx["mode"] == "agent_execution"
    assert set(ctx["variants"]) == {"C", "D"}
    assert ctx["framework"] == jobs.FRAMEWORK and ctx["limits"] == jobs.ZERO
    assert ctx["permissions"]["network"] == "loopback"
    assert "initial" not in r.text and "answer" not in r.text
    body = {k: preview[k] for k in ("plan_id", "seal")}
    body["evidence_jsonl"] = ""
    assert client.post(START, json={**body, "evidence_jsonl": "{}"}).status_code == 409
    assert client.post(START, json={**body, "access_token": "test"}).status_code == 422
    started = client.post(START, json=body)
    assert started.status_code == 202, started.text
    assert client.post(START, json=body).json() == started.json()
    url = f"/api/runs/{started.json()['run_id']}/evaluation"
    progress = client.get(url + "/progress").json()
    assert progress["agent_execution"] and progress["state"] == "queued"
    assert progress["planned"] == (8 if business == "library-transfer" else 44)
    assert client.get(url).status_code == 409
    return url


def inspect(client, url):
    r = client.get(url + "/export")
    assert r.status_code == 200, r.text[:240]
    for forbidden in (
        "/Users/",
        "api_key",
        "payload_sha",
        "id_sha",
        "expected_answer",
        '"workspace_path"',
        '"content":',
    ):
        assert forbidden not in r.text
    archive = r.json()
    report = archive["report"]
    assert report["source"] == "simulation" and report["model"] is None
    assert report["offline"] == {"external_calls": 0, "micro_cny": 0}
    summary = report["assessments"]["agent_execution"]
    assert client.get(url).json()["assessments"]["agent_execution"] == summary
    assert summary["transport"] == "scripted_loopback"
    trials = {t["trial_id"]: t for t in archive["trials"]}
    assert (
        len(trials)
        == len(summary["rows"])
        == report["planned"]
        == summary["official"]["scored_attempts"]
    )
    for row in summary["rows"]:
        t = trials[row["trial_id"]]
        assert t["key"] == row["key"] and t["trace"] == row["trace_sha"]
        assert t["passed"] == row["file_correct"] and t["family"] == row["family"]
        assert len(t["events"]) == len(row["calls"]) - 1
        assert [e["turn"] for e in t["events"]] == list(range(1, len(row["calls"])))
        if row["status"] == "no_file":
            assert not t["passed"] and t["file_sha256"] is None and t["answer"] == ""
            assert t["delivery"]["status"] == "missing_file" and t["final_reply"]
        else:
            assert t["answer"] and t["file_sha256"]
    tid = next(k for k, t in trials.items() if not t["answer"])
    assert client.get(url + "/trials/" + tid).json() == trials[tid]
    return summary


def same_as_replay(report, source):
    frozen = json.loads((source / "report.json").read_text())
    for field in (
        "arms",
        "official",
        "protocol",
        "transport",
        "outcomes",
        "families",
        "local_gateway_calls",
        "receipts_sha",
    ):
        assert report[field] == frozen[field]
    assert [
        {k: v for k, v in r.items() if k not in ("trial_id", "family")} for r in report["rows"]
    ] == json.loads((source / "trials.json").read_text())


def test_p3_read_only_archive(site, monkeypatch):
    client, _ = site
    report = inspect(client, ARCHIVE)
    same_as_replay(report, CAPTURE)
    assert report["outcomes"]["write_outcomes"]["no_file"] == 4
    data = ar.data
    for filename in ("agent.json", "report.json", "SKILL.md", "probes.jsonl"):
        monkeypatch.setattr(
            ar, "data", lambda p, f=filename: data(p) + (b" " if p.name == f else b"")
        )
        assert client.get(ARCHIVE).status_code == 409


def replay(pack, out, *args, **kwargs):
    out.mkdir()
    for name in ("agent.json", "plan.json", "replies.json", "sha256.json"):
        shutil.copyfile(CAPTURE / name, out / name)


def test_p3_replay_library_in_isolated_worker(site, monkeypatch, tmp_path):
    """Even without installed Harbor, exercise the actual launch command with recorded output."""
    client, factory = site
    url = queue(client)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-must-stay-in-parent")
    original = Path.is_file
    binaries = {
        ar.ROOT / "benchmark_runs/nvcheck" / name for name in ("nv/bin/python", "bin/opencode")
    }
    monkeypatch.setattr(Path, "is_file", lambda p: p in binaries or original(p))
    launched = []

    def recorded(command, *, env, **kwargs):
        assert command[1:4] == ["-B", "-m", "scripts.agent_execution"]
        assert command[5:7] == ["--capture", "--out"]
        assert set(env) == {"HOME", "LANG", "PATH", "PYTHONNOUSERSITE"}
        assert env["HOME"] == str(Path(command[4]).parent)
        assert "test-must-stay-in-parent" not in str((command, env))
        out = Path(command[7])
        out.mkdir()
        # Supply only the raw material. The worker must reconstruct both derived reports.
        for name in ("agent.json", "plan.json", "replies.json", "sha256.json"):
            shutil.copyfile(LIBRARY / name, out / name)
        launched.append(out)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", recorded)
        assert worker.work_once(factory) == "completed"
    assert len(launched) == 1 and not launched[0].exists()
    same_as_replay(inspect(client, url), LIBRARY)
    rescore(PACK / "library-transfer", LIBRARY, tmp_path / "again")
    for name in ("report.json", "trials.json"):
        assert (tmp_path / "again" / name).read_bytes() == (LIBRARY / name).read_bytes()


def test_p3_queue_reuses_offline_receipts(team, monkeypatch):
    admin, outsider, factory = team
    url = queue(admin, "store-roster")
    monkeypatch.setattr(jobs, "simulate", replay)
    assert worker.work_once(factory) == "completed"
    assert worker.work_once(factory) is None
    assert inspect(admin, url)["outcomes"] == inspect(admin, ARCHIVE)["outcomes"]
    for suffix in ("", "/export", "/progress", "/trials"):
        assert outsider.get(url + suffix).status_code in (403, 404)

    # A missing result has a None subject in dimensions.evaluate, never an empty text answer.
    rows = admin.get(url + "/export").json()["trials"]
    _, _, items, _ = verified(prepare(PACK / "store-roster"), CAPTURE)
    subjects = {TrialKey(**r["grade"]["key"]): r["subject_sha"] for r in items}
    expected = {}
    for row in rows:
        if row["delivery"]["status"] != "missing_file":
            continue
        tid = row["trial_id"]
        path = "/api/evaluations/assessments/1"
        subject = admin.post(path, json={"trial_id": tid}).json()["subject_sha"]
        verdict = {
            "subject_sha": subject,
            "rubric": "提交文件",
            "passed": False,
            "reason": "工作区没有结果文件",
        }
        assert admin.post(path, json={"trial_id": tid, "verdict": verdict}).status_code == 200
        expected[tid] = subjects[TrialKey(**row["key"])]
    ratings = admin.post("/api/evaluations/reviews/1/export", json={}).json()["ratings"]
    assert len(ratings) == 4
    assert {v["trial_id"]: v["offline_subject_sha"] for v in ratings} == expected


def test_p3_changed_evidence_cannot_publish_through_generic_report(site, monkeypatch):
    client, factory = site
    url = queue(client, "store-roster")
    monkeypatch.setattr(jobs, "simulate", replay)
    assert worker.work_once(factory) == "completed"
    generic = "/api/runs/1/report"
    assert client.get(generic).status_code == 200
    with factory() as db:
        row = db.query(m.EvaluationTrial).first()
        row.detail = {**row.detail, "events": []}
        db.commit()
    for path in (url, url + "/trials", url + "/export", generic):
        assert client.get(path).status_code == 409, path


def test_p3_invalid_input_and_swapped_receipts(site, monkeypatch):
    c, factory = site
    spec = request_pack()
    for invalid in (
        {"agent": "pi"},
        {"mode": "simulation"},
        {"files": {**spec["files"], "../bad": "x"}},
        {"files": {**spec["files"], "SKILL.v2.md": "extra"}},
        {"files": {**spec["files"], "probes.jsonl": "{}"}},
    ):
        assert c.post(PREVIEW, json={**spec, **invalid}).status_code == 422
    url = queue(c)
    monkeypatch.setattr(jobs, "simulate", lambda pack, out, *a, **kw: shutil.copytree(CAPTURE, out))
    assert worker.work_once(factory) == "failed"
    assert c.get(url + "/progress").json()["state"] == "failed"
    assert c.get(url + "/export").status_code == 409


@pytest.mark.parametrize("fault", ["lost_inventory", "fabricated_score", "partial_coverage"])
def test_p3_reject_conflicting_receipts_even_with_rebuilt_manifest(site, monkeypatch, fault):
    c, factory = site
    url = queue(c, "store-roster")

    def invalid(pack, out, *args, **kwargs):
        replay(pack, out)
        name = "replies.json" if fault == "lost_inventory" else "agent.json"
        data = json.loads((out / name).read_text())
        if fault == "lost_inventory":
            next(row for row in data.values() if not row["file_sha256"]).pop("workspace")
        elif fault == "fabricated_score":
            r = next(row for row in data["records"] if row["reward"]["correct_file"] == 0)
            r["reward"].update(correct_file=1, overall=1)
        else:
            next(iter(data["official"].values()))["scored_attempts"] -= 1
        (out / name).write_text(json.dumps(data))
        manifest = json.loads((out / "sha256.json").read_text())
        manifest[name] = ar.digest((out / name).read_bytes())
        (out / "sha256.json").write_text(json.dumps(manifest))

    monkeypatch.setattr(jobs, "simulate", invalid)
    assert worker.work_once(factory) == "failed"
    assert c.get(url + "/progress").json()["done"] == 0
    assert c.get(url).status_code == c.get(url + "/export").status_code == 409


@pytest.mark.skipif(
    os.getenv("LOOPFORGE_LOCAL_SANDBOX_TEST") != "1", reason="requires local Harbor and OpenCode"
)
def test_p3_library_real_tools_no_model(site, monkeypatch, tmp_path):
    c, factory = site
    url = queue(c)
    simulate = jobs.simulate
    proof = tmp_path / "capture"

    def collect(pack, out, *args, **kwargs):
        simulate(pack, out, *args, **kwargs)
        proof.mkdir()
        for name in ("agent.json", "plan.json", "replies.json", "sha256.json"):
            shutil.copyfile(out / name, proof / name)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", POPEN)
        patch.setattr(jobs, "simulate", collect)
        assert worker.work_once(factory) == "completed", c.get(url + "/progress").json()
    report = inspect(c, url)
    rescore(PACK / "library-transfer", proof, tmp_path / "rescore")
    same_as_replay(report, tmp_path / "rescore")
    assert report["families"] == report["independent_tasks"] == 4
    o = report["outcomes"]
    assert o["official_passes"] == 4 and o["trials"] == 8
    assert o["protected_incidents"] == 4 and o["protected_restored"] == 2
    assert o["tool_failures"] == 4 and o["tool_recovered"] == 2
    assert o["reply_vs_file"] == {"full_match": 4, "conflict": 2, "missing_file": 2}
    assert report["arms"]["C"]["routing"] is None
    assert (
        report["arms"]["D"]["routing"]["false_trigger"]
        == report["arms"]["D"]["routing"]["missed"]
        == 1
    )
