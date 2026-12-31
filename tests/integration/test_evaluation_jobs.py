"""API, persistent queue and old report compatibility. Never use the developer database."""

import json
import shutil
import socket
import subprocess
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from apps.api.app import models as m
from apps.api.app.core.database import Base, get_db
from apps.api.app.main import app
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from tests.site_login import sign_in

PREVIEW = "/api/evaluations/preview"
START = "/api/evaluations/runs"
PACK = ar.ROOT / "examples/skill-packs/fund-election"


@pytest.fixture
def site(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected subprocess or network")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(subprocess, "Popen", deny)
    engine = create_engine(f"sqlite:///{tmp_path}/site.db")

    @event.listens_for(engine, "connect")
    def foreign_keys(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    db = sessionmaker(engine)

    def session():
        with db() as s:
            yield s

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    c = TestClient(app)
    sign_in(c, db)
    assert c.post("/api/projects", json={"name": "Demo"}).json()["id"] == 1
    yield c, db
    c.close()
    engine.dispose()


def request_body(mode="imported"):
    files = {name: (PACK / name).read_text() for name in jobs.REQUIRED}
    if mode == "simulation":
        files["checks.yaml"] = (PACK / "checks.yaml").read_text()
    return {"name": "offline", "mode": mode, "project_id": 1, "files": files}


def prep(c, mode="imported"):
    response = c.post(PREVIEW, json=request_body(mode))
    assert response.status_code == 200
    preview = response.json()
    assert preview["preview"]["planned"] == 16
    assert "expected" not in response.text
    assert preview["preview"]["limits"] == {"requests": 0, "micro_cny": 0}
    text = (PACK / "fixture.jsonl").read_text()
    if mode == "imported":
        answers = {r["case"]: r["answer"] for r in map(json.loads, text.splitlines())}
        text = "\n".join(
            json.dumps({**r, "answer": answers[r["case"]] if r["candidate"] != "A" else "{}"})
            for r in preview["template"]
        )
    return {"plan_id": preview["plan_id"], "seal": preview["seal"], "evidence_jsonl": text}


def queue(c, mode="imported"):
    body = prep(c, mode)
    result = c.post(START, json=body)
    assert result.status_code == 202
    again = c.post(START, json=body)
    assert again.json() == result.json()
    assert c.post(START, json={**body, "evidence_jsonl": "different"}).status_code == 409
    return f"/api/runs/{result.json()['run_id']}/evaluation"


def test_round_trip(site):
    c, factory = site
    url = queue(c)
    assert c.get(url).status_code == 409
    progress = c.get(url + "/progress").json()
    assert progress["state"] == "queued" and progress["done"] == 0
    for action in ("start", "pause", "resume"):
        assert c.post("/api/runs/1/" + action).status_code == 409
    assert c.delete("/api/runs/1").status_code == 409
    assert c.post("/api/datasets/1/derive").status_code == 409
    assert c.get("/api/runs/1/config").json()["test_cases"] == []
    assert worker.work_once(factory) == "completed"
    assert worker.work_once(factory) is None
    assert c.get("/api/runs").json()[0]["has_report"]
    assert c.get("/api/runs/1/report").status_code == 200
    assert c.get("/api/tasks/1").json()["status"] == "completed"
    result = c.get(url + "/export").json()
    assert result["report"]["source"] == "imported"
    assert result["report"]["overall"]["D"]["execution"] is None
    assert len(result["trials"]) == 16
    assert all(not r["events"] and not r["execution"] for r in result["trials"])
    assert c.get(url + "/comparisons?before=A&after=B").json()[0]["metrics"]["fixed"] == 2
    assert c.get(url + "/progress").json()["done"] == 16
    events = c.get(url + "/events", headers={"Last-Event-ID": str(progress["event_id"])})
    assert "completed" in events.text and "queued" not in events.text
    assert c.get(url + "/events?after=999").content == b""
    with factory() as db:
        assert db.query(m.Run).count() == db.query(m.ArtifactVersion).count() == 1
        assert db.query(m.TestCase).count() == db.query(m.EvaluationVariant).count() == 4
    assert c.delete("/api/runs/1").status_code == 200
    assert c.get(url).status_code == 404
    with factory() as db:
        for table in (m.EvaluationTrial, m.EvaluationPlan, m.EvaluationVariant, m.Report, m.RunLog):
            assert not db.query(table).count()


def test_scripted_replay(site, monkeypatch):
    c, factory = site
    url = queue(c, "simulation")

    def replay(pack, out, fixture):
        shutil.copytree(ar.ROOT / ar.BASE / "skill-packs-01/fund-election", out)

    monkeypatch.setattr(jobs, "simulate", replay)
    assert worker.work_once(factory) == "completed"
    data = c.get(url + "/export").json()
    assert data["report"]["source"] == "simulation"
    assert data["report"]["offline_file_checks"]["fund-election"]["total"]["flagged_wrong"] == 4
    assert len([t for t in data["trials"] if t["events"]]) == 8
    assert c.get(url + "/trials?variant=D&route=loaded").json()["total"] == 2


@pytest.mark.parametrize(
    "kind", ["duplicate", "missing", "wrong_contract", "wrong_repeat", "changed_seal"]
)
def test_invalid_confirmation(site, kind):
    c, factory = site
    payload = prep(c)
    rows = list(map(json.loads, payload["evidence_jsonl"].splitlines()))
    if kind == "duplicate":
        rows[1] = rows[0]
    if kind == "missing":
        rows.pop()
    if kind == "wrong_contract":
        rows[0]["contract"] = "other"
    if kind == "wrong_repeat":
        rows[0]["repeat"] = True
    if kind == "changed_seal":
        payload["seal"] = "other"
    payload["evidence_jsonl"] = "\n".join(map(json.dumps, rows))
    assert c.post(START, json=payload).status_code == (409 if kind == "changed_seal" else 422)
    with factory() as db:
        assert db.query(m.EvaluationPlan).one().state == "preview"
        assert db.query(m.Run).count() == 0


@pytest.mark.parametrize(
    "kind",
    [
        "extra_file",
        "eval",
        "custom",
        "budget",
        "live",
        "key",
        "bad_yaml",
        "dup_case",
        "bad_checks",
        "too_many",
    ],
)
def test_reject_unsafe_input(site, kind):
    c, factory = site
    spec = request_body("simulation")
    files = spec["files"]
    if kind == "extra_file":
        files["../file.txt"] = "unwanted"
    if kind == "eval":
        files["evaluator.py"] = "raise RuntimeError"
    if kind == "custom":
        files["config.yaml"] = files["config.yaml"].replace("strict_json", "custom")
    if kind == "budget":
        spec["requests"] = 50
    if kind == "live":
        spec["mode"] = "live"
    if kind == "key":
        spec["api_key"] = "secret-text"
    if kind == "bad_yaml":
        files["config.yaml"] = "!!python/object:bad {}"
    if kind == "dup_case":
        files["dataset.jsonl"] += "\n" + files["dataset.jsonl"].splitlines()[0]
    if kind == "bad_checks":
        files["checks.yaml"] = "- fields: {field: {$ref: file:///untrusted}}"
    if kind == "too_many":
        files["config.yaml"] = files["config.yaml"].replace("repeats: 1", "repeats: 100000")
    r = c.post(PREVIEW, json=spec)
    assert r.status_code == 422 and "secret-text" not in r.text
    with factory() as db:
        assert not db.query(m.EvaluationPlan).count()


@pytest.mark.parametrize("kind", ["slot", "config", "variant", "evidence", "dataset", "skill"])
def test_corrupted_queue(site, kind):
    c, factory = site
    url = queue(c)
    with factory() as db:
        plan = db.query(m.EvaluationPlan).one()
        if kind == "dataset":
            db.query(m.TestCase).first().expected_answer = "changed"
        if kind == "skill":
            db.query(m.ArtifactVersion).first().content = "changed"
        if kind == "slot":
            db.delete(db.query(m.EvaluationTrial).first())
        if kind == "variant":
            db.query(m.EvaluationVariant).first().settings = {}
        if kind == "evidence":
            plan.evidence += " "
        if kind == "config":
            plan.seal = "wrong"
        db.commit()
    assert worker.work_once(factory) == "failed"
    assert c.get(url + "/progress").json()["state"] == "failed"
    assert c.get(url + "/export").status_code == 409
    assert not c.get("/api/runs").json()[0]["has_report"]


def test_reclaim_and_recheck(site):
    c, factory = site
    url = queue(c)
    with factory() as db:
        token = worker.claim(db)
        assert token and worker.work_once(factory) is None
        job = db.query(m.EvaluationPlan).one()
        job.lease_until = datetime.now() - timedelta(seconds=1)
        db.commit()
    assert worker.work_once(factory) == "completed"
    with factory() as db:
        assert worker.owned(db, token) is None
        row = db.query(m.EvaluationTrial).first()
        row.detail = {**row.detail, "passed": not row.detail["passed"]}
        db.commit()
    assert c.get(url).status_code == 409


def test_ux_preview_and_versions(site):
    c, factory = site
    spec = request_body()
    spec.pop("project_id")
    spec["new_project"] = "冷库"
    files = spec["files"]
    original = files["dataset.jsonl"]
    files["dataset.jsonl"] = original.replace('"expected"', '"expect"', 1)
    bad = c.post(PREVIEW, json=spec)
    assert bad.status_code == 422 and "第 1 行" in bad.text and "expected" in bad.text
    with factory() as db:
        assert db.query(m.Project).count() == 1
    files["dataset.jsonl"] = original
    files["SKILL.v2.md"] = files["SKILL.md"] + "\n另一版本"
    r = c.post(PREVIEW, json=spec)
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["preview"]["project_id"] == 2
    assert len(plan["template"]) == 8
    gold = {r["id"]: r["expected"] for r in map(json.loads, original.splitlines())}
    answers = [
        dict(t, answer=json.dumps(gold[t["case"]]) if t["candidate"] == "V2" else "{}")
        for t in plan["template"]
    ]
    body = {k: plan[k] for k in ("seal", "plan_id")}

    def submit(rows):
        return c.post(START, json={**body, "evidence_jsonl": "\n".join(map(json.dumps, rows))})

    assert submit(answers[:-1]).status_code == 422
    assert (
        submit([dict(answers[0], contract=answers[1]["contract"]), *answers[1:]]).status_code == 422
    )
    r = submit(answers)
    assert r.status_code == 202, r.text
    url = f"/api/runs/{r.json()['run_id']}/evaluation"
    assert c.get(url + "/progress").json()["queued_seconds"] >= 0
    assert worker.work_once(factory) == "completed", c.get(url + "/progress").json()
    result = c.get(url + "/selection?before=V1&after=V2").json()
    assert len(result["trials"]) == 8
    assert result["comparison"]["metrics"]["fixed"] == 4
    assert c.get(url + "/export").json()["report"]["variants"] == ["V1", "V2"]


def test_scope_export(site):
    c, _ = site
    base = "/api/runs/p2-reliability-02/evaluation/selection"
    path = base + "?before=baseline&after=checked&business=airing&skill_arm=D&flag=harm"
    result = c.get(path).json()
    assert len(result["trials"]) == 24 and result["flag"] == "harm"
    assert {(t["key"]["business"], t["key"]["candidate"]) for t in result["trials"]} == {
        ("airing", "D")
    }
    assert result["comparison"]["metrics"]["harmed"] == 2
    assert result["comparison"]["metrics"]["fixed"] == 0
    policy = c.get(base + "?before=D&after=C&policy=checked&business=airing").json()
    assert len(policy["trials"]) == 24
    assert all(t["variant"] == "checked" for t in policy["trials"])
    assert c.get(path + "&policy=checked").status_code == 422


def test_second_skill_affects_contract_and_integrity(site):
    c, factory = site
    spec = request_body()
    files = spec["files"]
    files["SKILL.v2.md"] = files["SKILL.md"]
    assert c.post(PREVIEW, json=spec).status_code == 422
    files["SKILL.v2.md"] += "\nA"
    first = c.post(PREVIEW, json=spec).json()
    files["SKILL.v2.md"] += "\nB"
    second = c.post(PREVIEW, json=spec).json()
    assert first["seal"] != second["seal"]
    body = {k: second[k] for k in ("plan_id", "seal")}

    def answers(plan):
        return "\n".join(json.dumps({**t, "answer": "{}"}) for t in plan["template"])

    assert c.post(START, json={**body, "evidence_jsonl": answers(first)}).status_code == 422
    assert c.post(START, json={**body, "evidence_jsonl": answers(second)}).status_code == 202
    with factory() as db:
        db.query(m.ArtifactVersion).filter_by(version_label="second").one().content = "changed"
        db.commit()
    assert worker.work_once(factory) == "failed"
    assert c.get("/api/runs/1/evaluation").status_code == 409


def test_paired_sandbox_rejects_duplicate_script(site):
    c, _ = site
    spec = request_body("simulation")
    spec["files"]["SKILL.v2.md"] = spec["files"]["SKILL.md"] + "\nnew"
    plan = c.post(PREVIEW, json=spec).json()
    assert plan["preview"]["control_files"] == plan["preview"]["planned"] == 8
    assert plan["preview"]["limits"] == {"requests": 0, "micro_cny": 0}
    rows = [dict(t, load_skill=True, answer="{}") for t in plan["template"]]
    rows[-1] = rows[0]
    body = {k: plan[k] for k in ("plan_id", "seal")}
    r = c.post(START, json={**body, "evidence_jsonl": "\n".join(map(json.dumps, rows))})
    assert r.status_code == 422 and "第 8 行" in r.text
