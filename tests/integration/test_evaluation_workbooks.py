"""Real workbook evaluation via the same authenticated workbench, queue and archive."""

import io
import subprocess
from hashlib import sha256
from zipfile import ZipFile

import pytest

from apps.api.app import models as m
from apps.worker.evaluations import work_once
from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE
from tests.integration import test_evaluation_access as access_site
from tests.integration.test_evaluation_jobs import START

CATALOG = "/api/evaluations/workbooks"
PREVIEW = CATALOG + "/preview"
REQUEST = {"project_id": 1, "name": "核对公式与列格式", "ids": ["31011", "379-36"]}
site = access_site.site
team = access_site.team
POpen = subprocess.Popen
cached = pytest.mark.skipif(not DEFAULT_ARCHIVE.exists(), reason="public train archive not cached")


def preview(client, spec=REQUEST):
    response = client.post(PREVIEW, json=spec)
    assert response.status_code == 200, response.text[:300]
    plan = response.json()
    ctx = plan["preview"]
    assert ctx["mode"] == "workbook" and ctx["planned"] == 2 * len(spec["ids"])
    assert ctx["ids"] == spec["ids"] and ctx["limits"] == {"requests": 0, "micro_cny": 0}
    assert "golden.xlsx" not in response.text and "answer_sha" not in response.text
    return {"plan_id": plan["plan_id"], "seal": plan["seal"], "evidence_jsonl": ""}


@cached
def test_site_real_workbooks(team, monkeypatch):
    admin, outsider, factory = team
    # Keep the fixture's socket guard. Only this offline test needs local CLI workers.
    monkeypatch.setattr(subprocess, "Popen", POpen)
    response = admin.get(CATALOG)
    assert response.status_code == 200
    assert len(response.json()["items"]) == 12
    assert "answer_sha" not in response.text
    spec = preview(admin)
    assert admin.post(START, json={**spec, "seal": "bad"}).status_code == 409
    assert admin.post(START, json={**spec, "evidence_jsonl": "external"}).status_code in (409, 422)
    assert outsider.post(START, json=spec).status_code in (403, 404)
    run = admin.post(START, json=spec)
    assert run.status_code == 202
    assert admin.post(START, json=spec).json() == run.json()
    rid = run.json()["run_id"]
    base = f"/api/runs/{rid}/evaluation"
    assert admin.get(base + "/progress").json()["workbook"]
    assert admin.get(base).status_code == 409
    assert work_once(factory) == "completed", admin.get(base + "/progress").text
    assert work_once(factory) is None
    report = admin.get(base).json()
    assert report["source"] == "workbook" and report["valid"] == report["planned"] == 4
    assert report["offline"]["external_calls"] == report["offline"]["micro_cny"] == 0
    assert report["overall"]["V2"]["business"]["passed"] == 2
    assert report["overall"]["V1"]["business"]["passed"] == 0
    result = report["assessments"]["workbook"]
    rows = {(row["variant"], row["id"]): row for row in result["deliveries"]}
    assert len(rows) == 4
    formula = rows["V2", "31011"]
    assert formula["official_ok"] and formula["formula"]["reason"] == "formula_missing"
    assert formula["changes"] == [{"sheet": "Sheet1", "cell": "D6", "value": 120}]
    assert formula["formula"]["probe"]["status"] in ("unverified", "fail")
    assert rows["V1", "379-36"]["format"]["requirements"]["status"] == "fail"
    assert rows["V2", "379-36"]["format"]["requirements"]["status"] == "pass"
    exported = admin.get(base + "/export")
    assert exported.status_code == 200
    assert exported.json()["report"]["assessments"]["workbook"] == result
    assert len(exported.json()["trials"]) == 4
    assert exported.json()["comparisons"][0]["metrics"]["fixed"] == 2
    assert "golden.xlsx" not in exported.text and "/Users/" not in exported.text
    assert admin.get(base + "/progress").json()["done"] == 4
    assert admin.get(f"/api/evaluations/regressions/source/{rid}").status_code == 409
    assert admin.get(f"/api/runs/{rid}/iteration/baseline?variant=V1").status_code == 409
    for route in ("reviews", "assessments"):
        assert admin.post(f"/api/evaluations/{route}/{rid}", json={}).status_code == 422, route
    url = base + "/workbooks/" + formula["trial_id"]
    assert outsider.get(url).status_code in (403, 404)
    assert access_site.grant(admin, "viewer").status_code == 200
    assert outsider.post(PREVIEW, json=REQUEST).status_code == 403
    file = outsider.get(url)
    assert file.status_code == 200 and sha256(file.content).hexdigest() == formula["output_sha"]
    assert "xl/workbook.xml" in ZipFile(io.BytesIO(file.content)).namelist()
    assert admin.get(base + "/workbooks/unknown").status_code == 404
    # Corrupted or missing deliveries must not remain downloadable or present a successful report.
    with factory() as db:
        db.get(m.WorkbookDelivery, (spec["plan_id"], formula["trial_id"])).content = b"modified"
        db.commit()
    for route in (url, base, base + "/export", f"/api/runs/{rid}/report"):
        assert admin.get(route).status_code == 409, route
    assert admin.delete(f"/api/runs/{rid}").status_code == 200
    with factory() as db:
        assert db.query(m.WorkbookDelivery).count() == 0
    assert admin.get(url).status_code == 404


def test_reject_free_input_and_paths(site):
    admin, factory = site
    for changes in (
        {"ids": []},
        {"ids": ["31011", "31011"]},
        {"ids": ["../path"]},
        {"ids": ["999999"]},
        {"files": {"model.py": "code"}},
        {"script": "upload"},
        {"api": "not-allowed"},
    ):
        assert admin.post(PREVIEW, json={**REQUEST, **changes}).status_code == 422
    with factory() as db:
        assert db.query(m.EvaluationPlan).count() == 0


def test_missing_source_is_a_local_setup_error(site, monkeypatch, tmp_path):
    from packages.benchmark import spreadsheet_source

    admin, factory = site
    monkeypatch.setattr(spreadsheet_source, "DEFAULT_ARCHIVE", tmp_path / "secret-local-directory")
    for r in (admin.get(CATALOG), admin.post(PREVIEW, json=REQUEST)):
        assert r.status_code == 503
        assert "secret-local-directory" not in r.text
    with factory() as db:
        assert db.query(m.EvaluationPlan).count() == 0


@cached
@pytest.mark.parametrize("change", ["manifest", "permission", "interrupted", "incomplete"])
def test_recheck_binding_and_no_partial_publication(team, monkeypatch, change):
    from scripts import spreadsheet_iteration

    admin, member, factory = team
    assert access_site.grant(admin, "editor").status_code == 200
    spec = preview(member)
    if change == "manifest":
        # A changed source or script invalidates a preview even for a matching ID.
        original = spreadsheet_iteration.workbook_catalog

        def changed():
            rows = original()
            for row in rows:
                row["script_sha"]["V1"] = "changed"
            return rows

        monkeypatch.setattr(spreadsheet_iteration, "workbook_catalog", changed)
        assert member.post(START, json=spec).status_code == 409
        assert work_once(factory) is None
        return
    start = member.post(START, json=spec)
    assert start.status_code == 202
    base = f"/api/runs/{start.json()['run_id']}/evaluation"
    called = []

    def stop(*args, on_check, **kwargs):
        called.append(True)
        on_check()
        if change == "interrupted":
            raise subprocess.TimeoutExpired("private-script-path", 1)
        return []

    monkeypatch.setattr(spreadsheet_iteration, "run_workbooks", stop)
    if change == "permission":
        assert access_site.grant(admin, "viewer").status_code == 200
    assert work_once(factory) == "failed"
    assert len(called) == int(change != "permission")
    progress = admin.get(base + "/progress")
    assert progress.json()["done"] == 0 and "private-script-path" not in progress.text
    assert admin.get(base).status_code == 409
    with factory() as db:
        assert db.query(m.WorkbookDelivery).count() == db.query(m.Report).count() == 0


@cached
def test_full_public_queue_export_and_reopen_without_cache(site, monkeypatch, tmp_path):
    from packages.benchmark import spreadsheet_source

    admin, factory = site
    monkeypatch.setattr(subprocess, "Popen", POpen)
    ids = [r["id"] for r in admin.get(CATALOG).json()["items"]]
    confirmation = preview(admin, {"new_project": "交付复核", "name": "公开开发集", "ids": ids})
    run = admin.post(START, json=confirmation).json()["run_id"]
    base = f"/api/runs/{run}/evaluation"
    assert work_once(factory) == "completed", admin.get(base + "/progress").text
    # Historical evidence must survive a missing local source or calculator.
    monkeypatch.setattr(spreadsheet_source, "DEFAULT_ARCHIVE", tmp_path / "gone")
    monkeypatch.setenv("PATH", "")
    assert admin.get(CATALOG).status_code == 503
    export = admin.get(base + "/export").json()
    report = export["report"]
    assert report["cases"] == 12 and len(export["trials"]) == 24
    assert admin.get(f"/api/runs/{run}/report").status_code == 200
    rows = report["assessments"]["workbook"]["deliveries"]
    assert {(r["id"], r["variant"]) for r in rows} == {(i, v) for i in ids for v in ("V1", "V2")}
    assert all(r["protected_ok"] and r["official_ok"] == (r["variant"] == "V2") for r in rows)
    v2 = [r for r in rows if r["variant"] == "V2"]
    assert sum(r["formula"]["reason"] == "formula_missing" for r in v2) == 6
    assert sum(r["format"]["requirements"]["status"] == "pass" for r in v2) == 4
    assert sum(r["format"]["requirements"]["status"] == "fail" for r in rows) == 2
    assert all(not r["format"]["protected"]["changed_cells"] for r in rows)
    with factory() as db:
        products = db.query(m.WorkbookDelivery).filter_by(plan_id=confirmation["plan_id"]).all()
        assert {r.trial_id: sha256(r.content).hexdigest() for r in products} == {
            r["trial_id"]: r["output_sha"] for r in rows
        }
    assert admin.get(base + "/export").json() == export
