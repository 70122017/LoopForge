"""Regression scheduling through the site API. Temporary database, no providers."""

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest

from apps.api.app import evaluation_store as store
from apps.api.app import models as m
from apps.api.app import regressions as clock
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from tests.integration.test_evaluation_access import PW, USERS, grant, login
from tests.integration.test_evaluation_access import team as team_fixture
from tests.integration.test_evaluation_dispatch import dbsite as sandbox_fixture
from tests.integration.test_evaluation_jobs import PACK, PREVIEW, START, queue, request_body
from tests.integration.test_evaluation_jobs import site as site_fixture

dbsite = sandbox_fixture
site = site_fixture
team = team_fixture
API = "/api/evaluations/regressions"
SOURCE = API + "/source/1"
SID = API + "/1"
HISTORY = SID + "/history"
NOW = datetime(2026, 12, 28, 10, 0)


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: NOW)


def base(c, factory, mode="imported"):
    queue(c, mode)
    assert worker.work_once(factory) == "completed"
    meta = c.get(SOURCE)
    assert meta.status_code == 200, meta.text
    return {"baseline_sha": meta.json()["baseline_sha"], "interval_minutes": 60, "immediate": True}


def schedule(c, data):
    r = c.post(SOURCE, json=data)
    assert r.status_code == 201, r.text
    return r.json()


def change(c, action, revision=1, **kw):
    return c.post(SID, json={"action": action, "revision": revision, **kw})


def test_round_trip_and_drift(site, monkeypatch):
    c, f = site
    data = base(c, f)
    assert schedule(c, data)["next_at"] == "2026-12-28T10:00:00Z"
    assert c.post(SOURCE, json=data).status_code == 409
    assert worker.work_once(f) == "completed"
    assert worker.work_once(f) is None
    assert c.get(API + "/source/2").status_code == 409
    assert c.get(API).json()[0]["latest"]["run_id"] == 2
    entry = c.get(HISTORY).json()["entry"]
    assert entry["comparison"]["metrics"]["comparable"] == 16
    assert not entry["comparison"]["changes"]
    assert c.get("/api/runs/2/evaluation/export").status_code == 200
    assert c.delete("/api/runs/1").status_code == 409
    assert c.delete("/api/runs/2").status_code == 409
    with f() as db:
        assert store.by_run(db, 1).evidence_sha == store.by_run(db, 2).evidence_sha
        assert store.by_run(db, 1).id != store.by_run(db, 2).id
        assert db.query(m.EvaluationCharge).count() == 0
    assert clock.dispatch_due(f, NOW + timedelta(hours=3, minutes=15)) == 3
    # Inject a scoring change before aggregation so the new report and its rows agree.
    original = jobs.skill_dimensions.submitted

    def drift(*args):
        plan, grades, evidence, extra = original(*args)
        grade = next(t for t in grades if t.passed)
        grade.passed = grade.official = False
        grade.fields = {k: "wrong_value" for k in grade.fields}
        return plan, grades, evidence, extra

    monkeypatch.setattr(jobs.skill_dimensions, "submitted", drift)
    assert worker.work_once(f) == "completed"
    r = c.get(HISTORY).json()
    assert r["count"] == 2 and r["schedule"]["skipped"] == 2
    assert r["entry"]["scheduled_at"] == "2026-12-28T13:00:00Z"
    assert r["schedule"]["next_at"] == "2026-12-28T14:00:00Z"
    assert r["entry"]["comparison"]["metrics"]["harmed"] == 1
    assert r["entry"]["comparison"]["changes"][0]["lost"]
    assert c.get(HISTORY + "?offset=1").json()["entry"]["comparison"]["changes"] == []


def test_conflicting_summary_is_not_published(site, monkeypatch):
    c, f = site
    url = queue(c)
    original = worker.versions.execute

    def inconsistent(*args):
        report, details = original(*args)
        row = next(t for t in details.values() if t.passed)
        row.passed = False
        return report, details

    monkeypatch.setattr(worker.versions, "execute", inconsistent)
    assert worker.work_once(f) == "failed"
    assert c.get(url + "/progress").json()["reason"] == "summary_mismatch"
    assert c.get(url).status_code == 409
    with f() as db:
        assert not db.query(m.Report).count()
        assert all(t.detail is None for t in db.query(m.EvaluationTrial))


def test_controls_and_clock(site):
    c, f = site
    r = schedule(c, {**base(c, f), "immediate": False, "first_at": "2026-12-28T18:10:00+08:00"})
    assert r["next_at"] == "2026-12-28T10:10:00Z"
    assert worker.work_once(f) is None
    assert change(c, "pause").status_code == 200
    assert change(c, "resume").status_code == 409
    assert clock.dispatch_due(f, NOW + timedelta(days=1)) is None
    assert change(c, "resume", 2).json()["state"] == "active"
    assert (
        change(c, "reschedule", 3, timing={"interval_minutes": 30, "immediate": True}).status_code
        == 200
    )
    assert clock.dispatch_due(f) == 2
    assert clock.dispatch_due(f, NOW + timedelta(minutes=30)) is None
    assert c.get(API).json()[0]["skipped"] == 1
    assert worker.work_once(f) == "completed"
    assert change(c, "stop", 6).json()["state"] == "stopped"
    assert change(c, "resume", 7).status_code == 409
    assert clock.dispatch_due(f, NOW + timedelta(days=2)) is None
    assert c.get(HISTORY).json()["count"] == 1
    assert any("定时回归" in x["change"] for x in c.get("/api/auth/changes").json())


def test_racing_workers(site):
    c, f = site
    schedule(c, base(c, f))
    barrier = Barrier(2)

    def fire(_):
        barrier.wait()
        return clock.dispatch_due(f)

    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(fire, range(2)))
    assert ids.count(2) == 1 and ids.count(None) == 1
    with f() as db:
        assert db.query(m.RegressionOccurrence).count() == 1 and db.query(m.Run).count() == 2


def test_permission_and_revocation(team):
    a, c, f = team
    data = base(a, f)
    assert c.post(SOURCE, json=data).status_code == 404
    assert grant(a, "viewer").status_code == 200
    assert c.post(SOURCE, json=data).status_code == 403
    assert grant(a, "editor").status_code == 200
    schedule(c, data)
    assert clock.dispatch_due(f) == 2
    assert grant(a, "reviewer").status_code == 200
    assert c.get(API).json()[0]["reason"] == "permission_revoked"
    assert change(c, "resume", 2).status_code == 403
    assert change(a, "resume", 2).status_code == 409
    assert change(a, "resume", 3).status_code == 403
    assert worker.work_once(f) == "failed"
    assert c.get(HISTORY).json()["entry"]["reason"] == "permission_revoked"
    assert grant(a, "remove").status_code == 200
    assert c.get(API).json() == []
    assert c.get(HISTORY).status_code == change(c, "stop", 2).status_code == 404
    assert grant(a, "editor").status_code == 200
    assert c.get(API).json()[0]["state"] == "paused"
    assert change(c, "resume", 3).status_code == 200
    assert a.patch(USERS + "/2", json={"enabled": False}).status_code == 200
    assert a.get(API).json()[0]["state"] == "paused"
    assert clock.dispatch_due(f, NOW + timedelta(days=1)) is None
    assert a.patch(USERS + "/2", json={"enabled": True}).status_code == 200
    assert login(c, pw=PW).status_code == 200
    assert c.get(HISTORY).json()["schedule"]["state"] == "paused"


def test_no_other_editor_control(team):
    a, c, f = team
    schedule(a, base(a, f))
    assert grant(a, "editor").status_code == 200
    assert change(c, "stop").status_code == 403
    assert grant(a, "manager").status_code == 200
    assert change(c, "pause").status_code == 200


def test_reject_invalid_sources_and_paid_fields(site):
    c, f = site
    queue(c)
    assert c.get(SOURCE).status_code == 409
    assert worker.work_once(f) == "completed"
    sha = c.get(SOURCE).json()["baseline_sha"]
    args = {"baseline_sha": sha, "interval_minutes": 20}
    for invalid in (
        {"interval_minutes": 0},
        {"interval_minutes": True},
        {"mode": "deepseek"},
        {"access_token": "none"},
        {"budget": 1},
        {"first_at": "2030-01-01T00:00"},
        {"first_at": "2026-12-26T23:55:00Z"},
    ):
        assert c.post(SOURCE, json={**args, **invalid}).status_code == 422
    assert c.post(SOURCE, json={**args, "baseline_sha": "0" * 64}).status_code == 409
    with f() as db:
        job = store.by_run(db, 1)
        job.snapshot = {**job.snapshot, "spec": {**job.snapshot["spec"], "mode": "deepseek"}}
        db.commit()
    assert c.post(SOURCE, json=args).status_code == 409
    assert not c.get(API).json()


def test_invalidated_baseline_and_atomic_rollback(site, monkeypatch):
    c, f = site
    schedule(c, base(c, f))
    original = store.enqueue

    def broken(*args):
        original(*args)
        raise ValueError("malformed")

    monkeypatch.setattr(store, "enqueue", broken)
    assert clock.dispatch_due(f) is None
    assert c.get(API).json()[0]["reason"] == "baseline_invalid"
    with f() as db:
        assert db.query(m.Run).count() == db.query(m.EvaluationPlan).count() == 1
        assert db.query(m.RegressionOccurrence).count() == 0
        store.by_run(db, 1).evidence += " "
        db.commit()
    assert change(c, "resume", 2).status_code == 409


def test_receipt_tamper_blocks_comparison(site):
    c, f = site
    schedule(c, base(c, f))
    assert worker.work_once(f) == "completed"
    with f() as db:
        db.query(m.EvaluationTrial).filter_by(plan_id=store.by_run(db, 2).id).first().detail = {}
        db.commit()
    entry = c.get(HISTORY).json()["entry"]
    assert entry["state"] == "invalid" and entry["comparison"] is None


def test_archived_simulation(site, monkeypatch):
    c, f = site

    def replay(pack, out, fixture):
        shutil.copytree(ar.ROOT / ar.BASE / "skill-packs-01/fund-election", out)

    monkeypatch.setattr(jobs, "simulate", replay)
    schedule(c, base(c, f, "simulation"))
    assert worker.work_once(f) == "completed"
    result = c.get(HISTORY).json()["entry"]["comparison"]
    assert result["metrics"]["comparable"] == 16 and result["changes"] == []
    with f() as db:
        before = store.read(db, store.by_run(db, 1))
        after = store.read(db, store.by_run(db, 2))
    trial = next(r for r in after.trials.values() if r.execution)
    trial.execution["readback"] = "not_read"
    trial.events.pop()
    trial.offline_file_check = {"outcome": "missed_wrong"}
    diff = clock.compare(before, after)
    assert diff["metrics"]["fixed"] == diff["metrics"]["harmed"] == 0
    assert len(diff["changes"]) == 1
    assert set(diff["changes"][0]["differences"]) == {"execution", "events", "offline_file_check"}


def test_two_skill_versions(site):
    c, f = site
    data = request_body()
    data["files"]["SKILL.v2.md"] = data["files"]["SKILL.md"] + "\ncheck"
    meta = c.post(PREVIEW, json=data).json()
    evidence = "\n".join(json.dumps({**r, "answer": "{}"}) for r in meta["template"])
    assert (
        c.post(
            START,
            json={"plan_id": meta["plan_id"], "seal": meta["seal"], "evidence_jsonl": evidence},
        ).status_code
        == 202
    )
    assert worker.work_once(f) == "completed"
    schedule(
        c,
        {
            "baseline_sha": c.get(SOURCE).json()["baseline_sha"],
            "interval_minutes": 5,
            "immediate": True,
        },
    )
    assert worker.work_once(f) == "completed"
    assert c.get(HISTORY).json()["entry"]["comparison"]["metrics"]["comparable"] == 8


def test_slow_worker_skips_overlapping_periods(site, monkeypatch):
    c, f = site
    schedule(c, base(c, f))
    assert clock.dispatch_due(f) == 2
    # Finishing a long sandbox without another clock poll must not cause a catch-up loop.
    stamps = iter((NOW, NOW + timedelta(hours=2, minutes=5)))
    monkeypatch.setattr(clock, "now", lambda: next(stamps))
    assert worker.work_once(f) == "completed"
    assert clock.dispatch_due(f, NOW + timedelta(hours=2, minutes=6)) is None
    assert c.get(API).json()[0]["skipped"] == 2
    assert clock.dispatch_due(f, NOW + timedelta(hours=3)) == 3


@pytest.mark.skipif(
    os.getenv("LOOPFORGE_LOCAL_SANDBOX_TEST") != "1", reason="requires local Harbor"
)
def test_local_regression_sandbox(dbsite):
    c, f = dbsite
    files = {name: (PACK / name).read_text() for name in jobs.REQUIRED}
    files["dataset.jsonl"] = files["dataset.jsonl"].splitlines()[0]
    case = json.loads(files["dataset.jsonl"])["id"]
    evidence = next(
        r
        for r in (PACK / "fixture.jsonl").read_text().splitlines()
        if json.loads(r)["case"] == case
    )
    meta = c.post(
        PREVIEW,
        json={"files": files, "new_project": "离线回归", "name": "登记复测", "mode": "simulation"},
    ).json()
    assert (
        c.post(
            START,
            json={"plan_id": meta["plan_id"], "seal": meta["seal"], "evidence_jsonl": evidence},
        ).status_code
        == 202
    )
    assert worker.work_once(f) == "completed", c.get("/api/runs/1/evaluation/progress").text
    schedule(
        c,
        {
            "baseline_sha": c.get(SOURCE).json()["baseline_sha"],
            "interval_minutes": 60,
            "immediate": True,
        },
    )
    assert worker.work_once(f) == "completed", c.get("/api/runs/2/evaluation/progress").text
    delta = c.get(HISTORY).json()["entry"]["comparison"]
    assert delta["metrics"]["comparable"] == 4
    assert delta["metrics"]["harmed"] == delta["metrics"]["fixed"] == 0
    for rid in (1, 2):
        result = c.get(f"/api/runs/{rid}/evaluation/export").json()
        assert result["report"]["offline"] == {"external_calls": 0, "micro_cny": 0}
        assert sum(t["execution"] is not None for t in result["trials"]) == 2
