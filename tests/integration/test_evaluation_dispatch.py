"""No external model. Run with LOOPFORGE_LOCAL_SANDBOX_TEST=1 to exercise installed Tier 3."""

import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app import evaluation_online as online
from apps.api.app import models as m
from apps.api.app.core.database import Base, get_db
from apps.api.app.main import app
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from scripts.skill_sandbox import Fixture, scripted
from tests.site_login import sign_in

PREVIEW = "/api/evaluations/preview"
START = "/api/evaluations/runs"
PACK = ar.ROOT / "examples/skill-packs/fund-election"


@pytest.fixture
def dbsite(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/fresh.db")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)

    def database():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setattr(online, "credentials", lambda: ("fake", "test-only"))
    monkeypatch.setattr(online, "ready", lambda: True)
    monkeypatch.setattr(online, "send", lambda p: pytest.fail("unexpected provider call"))
    with TestClient(app) as c:
        sign_in(c, factory)
        yield c, factory
    engine.dispose()


def preview(c, paired=False, budget=30, agent="opencode"):
    files = {f: (PACK / f).read_text() for f in ("dataset.jsonl", "SKILL.md", "config.yaml")}
    files["dataset.jsonl"] = files["dataset.jsonl"].splitlines()[0]
    if paired:
        files["SKILL.v2.md"] = files["SKILL.md"] + "\n检查完整性"
    data = {
        "files": files,
        "new_project": "新项目",
        "mode": "deepseek",
        "agent": agent,
        "name": "验证",
        "budget": {"requests": budget, "micro_cny": 1000000},
    }
    r = c.post(PREVIEW, json=data)
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["template"] == [] and p["preview"]["limits"] == data["budget"]
    return {
        "plan_id": p["plan_id"],
        "seal": p["seal"],
        "evidence_jsonl": "",
        "approve_budget": data["budget"],
        "access_token": "test-only",
    }


def test_paid_gate_and_failure(dbsite, monkeypatch):
    c, f = dbsite
    req = preview(c)
    assert c.post(START, json={**req, "access_token": ""}).status_code == 403
    assert c.post(START, json={**req, "approve_budget": None}).status_code == 422
    assert (
        c.post(
            START, json={**req, "approve_budget": {"requests": 31, "micro_cny": 1000000}}
        ).status_code
        == 422
    )
    assert c.post(START, json={**req, "evidence_jsonl": "answer"}).status_code == 422
    monkeypatch.setattr(online, "ready", lambda: False)
    assert c.post(START, json=req).status_code == 503
    monkeypatch.setattr(online, "ready", lambda: True)
    assert c.post(START, json=req).status_code == 202
    assert c.post(START, json=req).json()["run_id"] == 1

    def timeout(p):
        raise TimeoutError("never leak me")

    monkeypatch.setattr(online, "send", timeout)
    assert worker.work_once(f) == "failed"
    assert worker.work_once(f) is None
    status = c.get("/api/runs/1/evaluation/progress").json()
    assert status["billing"]["requests"] == status["billing"]["pending"] == 1, status
    assert status["reason"] == "provider_failed"
    assert c.get("/api/runs/1/evaluation").status_code == 409
    with f() as db:
        job = db.query(m.EvaluationPlan).one()
        assert "test-only" not in json.dumps(job.snapshot)


@pytest.mark.skipif(
    os.getenv("LOOPFORGE_LOCAL_SANDBOX_TEST") != "1", reason="requires local Harbor"
)
@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize("agent", ["opencode", "pi"])
def test_local_transport(dbsite, monkeypatch, paired, agent):
    c, f = dbsite
    req = preview(c, paired, agent=agent)
    sent = []

    def fake(payload):
        sent.append(payload)
        # Deliberately omit the correct output. The oracle is only in the verifier.
        if "tools" in payload and agent == "pi":
            from scripts.skill_sandbox import scripted_step

            paths = payload["tools"][0]["function"]["parameters"]["properties"]["path"]["enum"]
            steps = [("read", {"path": paths[0]})]
            if len(paths) == 3:
                steps.append(("read", {"path": paths[2]}))
            steps.append(("write", {"path": "/workspace/result.json", "content": '{"a":1}'}))
            if len(paths) == 3:
                steps.append(("read", {"path": "result.json"}))
            result = scripted_step(payload, steps, '{"a":2}')
            if paired and len(payload["messages"]) == 2:
                # Two reads in one model turn must not be billed as two requests.
                extra = scripted_step(payload, steps[1:], "")["choices"][0]["message"][
                    "tool_calls"
                ][0]
                extra["id"] = "call_skill"
                result["choices"][0]["message"]["tool_calls"].append(extra)
        elif "tools" in payload:
            result = scripted(
                payload, {"reg-01": Fixture(case="reg-01", answer='{"a":1}', load_skill=True)}
            )
        else:
            result = {"choices": [{"message": {"content": '{"a":1}'}}]}
        result["usage"] = {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        return result

    monkeypatch.setattr(online, "send", fake)
    real = online.execute
    raised = []

    def debug(*args):
        try:
            return real(*args)
        except Exception as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(online, "execute", debug)
    r = c.post(START, json=req)
    assert r.status_code == 202, r.text
    status = worker.work_once(f)
    if raised:
        raise raised[0]
    assert status == "completed", c.get("/api/runs/1/evaluation/progress").text
    exported = c.get("/api/runs/1/evaluation/export")
    assert exported.status_code == 200, exported.text
    out = exported.json()
    assert agent in out["report"]["framework"]
    assert len(out["trials"]) == (2 if paired else 4)
    if paired:
        assert {t["ledger"] for t in out["trials"]} == {"V1", "V2"}
        for trial in out["trials"]:
            assert trial["key"]["candidate"] == trial["variant"] == trial["ledger"]
            assert c.get("/api/runs/1/evaluation/trials/" + trial["trial_id"]).json() == trial
    expected = 10 if paired else 11
    if agent == "pi":
        expected = 8 if paired else 10
        files = [t for t in out["trials"] if t["execution"]]
        assert len(files) == 2
        for trial in files:
            assert trial["delivery"]["status"] == "conflict"
            if trial["variant"] == "C":
                assert trial["route"] is None
                assert trial["execution"]["readback"] == "not_read"
            else:
                assert trial["route"]["loads"] == 1
                assert trial["route"]["timing"] == ("same_message" if paired else "after_input")
                assert trial["execution"]["readback"] == "verified"
        assert all(
            "/private/" not in str(p) and "<docs>" not in str(p) and "_harbor-jobs" not in str(p)
            for p in sent
        )
    assert out["report"]["totals"]["calls"] == len(sent) == expected
    assert out["report"]["totals"]["micro_cny"] == len(sent) * 38
    assert all(
        "should_trigger" not in str(p)
        and "grader.py" not in str(p)
        and "本期方式': '再投资" not in str(p)
        and '"本期方式":"再投资"' not in str(p).replace(" ", "")
        for p in sent
    )
    assert all("test-only" not in str(p) and "/Users/" not in str(p) for p in sent)
    assert all(not t["passed"] for t in out["trials"])
    with f() as db:
        r = db.query(m.EvaluationCharge).first()
        r.settled = {**r.settled, "cost": 0}
        db.commit()
    assert c.get("/api/runs/1/evaluation").status_code == 409


def test_budget_and_crash(dbsite, tmp_path):
    c, f = dbsite
    req = preview(c, budget=4)
    assert c.post(START, json=req).status_code == 202
    with f() as db:
        worker.claim(db)
        job = db.query(m.EvaluationPlan).one()
        db.expunge(job)

    def answer(_):
        return {"usage": {"prompt_tokens": 10, "completion_tokens": 1}}

    for label in ("text", "agent"):
        ledger = online.Ledger(tmp_path / label, job, label, f)
        for _ in range(2):
            ledger.invoke(answer, label, "case", {})
    with pytest.raises(ar.InvalidArchive, match="budget_exhausted"):
        ledger.invoke(answer, "agent", "case", {})
    with f() as db:
        assert online.usage(db, job.id)["requests"] == 4
        from datetime import datetime

        db.get(m.EvaluationPlan, job.id).lease_until = datetime(2000, 1, 1)
        db.commit()
    assert worker.work_once(f) == "failed"
    assert c.get("/api/runs/1/evaluation/progress").json()["reason"] == "dispatch_already_started"


def test_excel(dbsite):
    from io import BytesIO

    from openpyxl import load_workbook

    c, _ = dbsite
    path = "/api/evaluations/excel/dataset"
    data = c.get(path).content
    assert "item-01" in c.post(path, content=data).json()["text"]
    assert c.post(path, content=b"not an excel file").status_code == 422
    assert c.post(path, content=b"a" * 2097153).status_code == 413
    sheet = load_workbook(BytesIO(data))
    sheet.active["B2"] = "=1+1"
    buf = BytesIO()
    sheet.save(buf)
    assert "公式" in c.post(path, content=buf.getvalue()).text
    sheet.create_sheet()
    buf = BytesIO()
    sheet.save(buf)
    assert "工作表" in c.post(path, content=buf.getvalue()).text


def test_decisions_are_bound_to_project_and_results(dbsite, monkeypatch):
    c, f = dbsite
    files = {k: (PACK / k).read_text() for k in ("SKILL.md", "dataset.jsonl", "config.yaml")}
    files["SKILL.v2.md"] = files["SKILL.md"] + "\n检查完整性"
    p = c.post(
        PREVIEW, json={"name": "复核", "new_project": "模拟", "mode": "imported", "files": files}
    ).json()
    payload = {k: p[k] for k in ("plan_id", "seal")}
    payload["evidence_jsonl"] = "\n".join(json.dumps({**r, "answer": "{}"}) for r in p["template"])
    run = c.post(START, json=payload).json()["run_id"]
    base = f"/api/runs/{run}/evaluation"

    def review(**kw):
        return c.post(f"/api/evaluations/reviews/{run}", json={"token": "review-1", **kw})

    assert review().status_code == 403
    monkeypatch.setenv(
        "LOOPFORGE_EVAL_REVIEWERS",
        json.dumps(
            {
                "甲": {"token": "review-1", "projects": [1]},
                "乙": {"token": "review-2", "projects": [2]},
                "丙": {"token": "test-only", "projects": [1]},
            }
        ),
    )
    assert review().status_code == 409
    assert worker.work_once(f) == "completed"
    before = c.get(base + "/export").json()
    assert review(token="review-2").status_code == 403
    assert review(token="test-only").status_code == 403
    meta = review().json()
    assert meta["reviewer"] == "甲" and meta["history"] == []
    assert meta["versions"] == [files["SKILL.md"], files["SKILL.v2.md"]]
    decision = {"decision": "hold", "reason": "需要复核", "binding": meta["binding"], "revision": 0}
    assert review(**{**decision, "reason": " "}).status_code == 422
    assert review(**{**decision, "binding": "wrong"}).status_code == 409
    assert review(**decision).status_code == 200
    assert review(**decision).status_code == 409
    assert review(**{**decision, "decision": "keep", "revision": 1}).status_code == 200
    history = review().json()["history"]
    assert [e["decision"] for e in history] == ["hold", "keep"]
    assert c.get(base + "/export").json() == before
    with f() as db:
        assert db.query(m.Run).count() == 1
        assert db.query(m.EvaluationCharge).count() == 0
        db.query(m.ArtifactVersion).filter_by(version_label="second").one().content = "changed"
        db.commit()
    assert review().status_code == 409
