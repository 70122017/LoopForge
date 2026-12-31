"""Exercise the site's real router with a temporary database, without startup, provider or sandbox."""

import json
import socket
import subprocess

import pytest
from fastapi.testclient import TestClient

from apps.api.app.core.database import get_db
from apps.api.app.main import app
from packages.evaluation import archives as ar
from scripts import reliability_report, skill_reliability
from tests.site_login import sign_in

P2 = "/api/runs/p2-reliability-02/evaluation"
MATRIX = "/api/runs/p1-matrix-02/evaluation"
SIM = "/api/runs/p1-fund-simulation/evaluation"
BASE = ar.ROOT / ar.BASE


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network or subprocess during archive replay")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(subprocess, "Popen", blocked)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from apps.api.app.core.database import Base

    engine = create_engine(f"sqlite:///{tmp_path}/archive.db")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)

    def session():
        with factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, session)
    with TestClient(app) as c:
        sign_in(c, factory)
        yield c
    engine.dispose()


def test_registry_and_old_routes(client):
    entries = client.get("/api/evaluations/archives").json()
    assert {x["run_id"]: x["planned"] for x in entries} == {
        "p2-reliability-02": 216,
        "p1-matrix-02": 128,
        "p1-fund-simulation": 16,
        "p3-agent-execution-01": 44,
    }
    assert "baseline" in client.get("/api/evaluations").json()[0]
    assert client.get("/api/runs/1/evaluation").status_code == 404
    assert client.get("/api/runs/.env/evaluation").status_code == 404
    assert client.post(P2).status_code == 405
    paths = client.get("/openapi.json").json()["paths"]
    assert all(
        set(methods) == {"get"} for p, methods in paths.items() if "/{run_id}/evaluation" in p
    )


def test_p2_original_offline_audit_and_export(tmp_path, client):
    out = tmp_path / "proof"
    reliability_report.export(ar.ROOT / ar.P2, out)
    for f in out.iterdir():
        assert f.read_bytes() == (ar.ROOT / ar.P2 / "report" / f.name).read_bytes()
    frozen = json.loads((out / "summary.json").read_text())
    download = client.get(P2 + "/export")
    assert "attachment" in download.headers["Content-Disposition"]
    assert not any(
        x in download.text
        for x in ("expected_answer", "/Users/", "api_key", "payload_sha", "id_sha")
    )
    payload = download.json()
    report = payload["report"]
    assert report == client.get(P2).json()
    assert report["complete"] and report["schema_version"] == "evaluation.v1"
    assert report["valid"] == report["planned"] == 216 and report["cases"] == 18
    assert report["totals"] == frozen["totals"]
    assert (report["totals"]["calls"], report["totals"]["micro_cny"]) == (827, 5931374)
    assert report["offline"] == {"external_calls": 0, "micro_cny": 0}
    assert report["overall"] == frozen["overall"]
    assert [report["overall"][v]["business"]["passed"] for v in report["variants"]] == [52, 52, 55]
    for label in ("by_business", "by_scope", "by_skill"):
        assert report[label] == {k: v["arms"] for k, v in frozen[label].items()}
    rows = payload["trials"]
    assert len({r["trial_id"] for r in rows}) == len(rows) == 216
    assert sum(r["usage"]["micro_cny"] for r in rows) == 5931374
    assert len({(r["ledger"], n) for r in rows for n in r["call_numbers"]}) == 827
    for detail, row in zip(
        rows, map(json.loads, (out / "trials.jsonl").read_text().splitlines()), strict=True
    ):
        assert detail["variant"] == row["mode"]
        for k in ("key", "trace", "route", "delivery", "fields", "passed", "usage", "call_numbers"):
            assert detail[k] == row[k]
        assert (
            detail["answer"]
            == [e["content"] for e in detail["events"] if e["tool"] == "write" and e["success"]][-1]
        )
        assert detail["correction"]["write_pass"][-1] == detail["passed"]
    for pair in payload["comparisons"]:
        ref = frozen["comparisons"][pair["before"] + "_to_" + pair["after"]]
        assert pair["metrics"] == {k: ref[k] for k in pair["metrics"]}
        assert pair["net_questions"] == ref["net_questions"]
        assert [
            {k: r[k] for k in ("key", "before", "after", "gained", "lost")} for r in pair["changes"]
        ] == ref["changes"]


@pytest.mark.parametrize("name", ["rental", "airing", "fund-election"])
def test_replay_p0_p1_and_offline_file_check(name, tmp_path, client):
    simulated = name == "fund-election"
    inputs = (
        {"simulated": BASE / "skill-packs-01" / name}
        if simulated
        else {"history": BASE / "harness-matrix-02"}
    )
    out = tmp_path / "proof"
    checks = skill_reliability.run(
        ar.ROOT / "examples/skill-packs" / name,
        out,
        reference=BASE / "skill-dimensions-01" / name,
        **inputs,
    )
    for f in out.iterdir():
        assert f.read_bytes() == (BASE / "skill-reliability-01" / name / f.name).read_bytes()
    data = client.get((SIM if simulated else MATRIX) + "/export").json()
    rpt = data["report"]
    assert rpt["offline_file_checks"][name] == checks
    trials = [r for r in data["trials"] if r["key"]["business"] == name]
    assert sum(t["offline_file_check"] is not None for t in trials) == checks["total"]["files"]
    assert all(t["correction"] is None for t in trials)
    assert all(rpt["assessments"][k]["status"] == "not_assessed" for k in ("model", "human"))
    if simulated:
        assert rpt["source"] == "simulation" and rpt["model"] is rpt["totals"] is None
        assert len(trials) == rpt["valid"] == 16 and all(t["usage"] is None for t in trials)
    else:
        assert rpt["valid"] == 128 and len(trials) == 64 and rpt["cases"] == 16
        assert (rpt["totals"]["calls"], rpt["totals"]["micro_cny"]) == (256, 1404930)
        assert [rpt["overall"][k]["business"]["passed"] for k in "ABCD"] == [16, 19, 16, 23]
        assert rpt["overall"]["C"]["routing"] is None
        assert len(data["comparisons"]) == 6
        cd = next(
            p["metrics"] for p in data["comparisons"] if (p["before"], p["after"]) == ("C", "D")
        )
        assert (cd["comparable"], cd["fixed"], cd["harmed"], cd["harmed_fields"]) == (32, 7, 0, 1)


def test_comparison_slices_and_evidence(client):
    def compare(query):
        (pair,) = client.get(P2 + "/comparisons?" + query).json()
        return pair

    main = compare("before=baseline&after=checked")
    m = main["metrics"]
    assert (m["comparable"], m["fixed"], m["harmed"], m["fixed_fields"], m["harmed_fields"]) == (
        72,
        6,
        3,
        19,
        15,
    )
    assert main["net_questions"] == {"better": 3, "same": 13, "worse": 2}
    assert compare("before=checked&after=baseline")["metrics"]["harmed"] == 6
    assert (
        compare("before=baseline&after=checked&business=airing&skill_arm=D")["metrics"][
            "comparable"
        ]
        == 12
    )
    assert compare("policy=checked")["metrics"]["comparable"] == 36
    change = next(c for c in main["changes"] if c["before"] and not c["after"])
    left, right = [
        client.get(P2 + "/trials/" + change[k]).json() for k in ("before_id", "after_id")
    ]
    assert left["key"] == right["key"] == change["key"]
    assert left["passed"] and not right["passed"] and right["variant"] == "checked"
    assert client.get(MATRIX + "/trials/" + left["trial_id"]).status_code == 404


def test_trial_filters_and_pagination(client):
    url = P2 + "/trials?business=rental&variant=baseline&skill_arm=D&repeat=1"
    page = client.get(url + "&limit=2").json()
    assert page["total"] == 6 and len(page["items"]) == 2
    assert "answer" not in page["items"][0] and "events" not in page["items"][0]
    assert page["items"][1] == client.get(url + "&limit=1&offset=1").json()["items"][0]
    assert client.get(url + "&offset=6").json()["items"] == []
    failed = client.get(url + "&case=r22").json()["items"][0]
    detail = client.get(P2 + "/trials/" + failed["trial_id"]).json()
    assert detail["execution"]["failed_actions"] == 1 and detail["passed"]
    assert any(not e["success"] for e in detail["events"])
    assert (
        client.get(P2 + "/trials?variant=checked&positive=false&route=false_trigger").json()[
            "total"
        ]
        == 5
    )
    assert client.get(MATRIX + "/trials?passed=false&delivery=invalid_file").json()["total"] >= 1


@pytest.mark.parametrize(
    "path",
    [
        "/comparisons?before=baseline",
        "/comparisons?before=checked&after=checked",
        "/comparisons?skill_arm=C&policy=checked",
        "/trials?offset=-1",
        "/trials?limit=101",
        "/trials?variant=missing",
    ],
)
def test_invalid_queries(client, path):
    assert client.get(P2 + path).status_code == 422


@pytest.mark.parametrize(
    "issue", ["missing", "duplicate", "swapped", "cost", "manifest", "provider"]
)
def test_broken_receipts_never_publish_scores(client, monkeypatch, issue):
    original = ar.data

    def corrupt(path):
        raw = original(path)
        if path == ar.P2 / "report/trials.jsonl":
            if issue == "missing":
                raise OSError("private path")
            rows = raw.splitlines()
            if issue == "duplicate":
                rows[1] = rows[0]
            if issue == "swapped":
                rows[0] = rows[0].replace(b"r21", b"a21")
            if issue == "cost":
                rows[0] = rows[0].replace(b"19912", b"19913")
            return b"\n".join(rows) + b"\n"
        if (issue == "manifest" and path.name == "sha256.txt") or (
            issue == "provider" and path.name == "provider.json"
        ):
            return raw + b" "
        return raw

    monkeypatch.setattr(ar, "data", corrupt)
    for suffix in ("", "/export", "/trials", "/comparisons"):
        result = client.get(P2 + suffix)
        assert result.status_code == 409 and result.json()["detail"]["complete"] is False
        assert "private path" not in result.text and "passed" not in result.text


@pytest.mark.parametrize("issue", ["missing", "duplicate", "swapped", "cost"])
def test_semantic_checks_even_after_file_verification(issue):
    entry = ar.CATALOG["p2-reliability-02"]
    files = ar.snapshot(entry)
    path = ar.P2 / "report/trials.jsonl"
    rows = list(map(json.loads, files[path].splitlines()))
    if issue == "missing":
        rows.pop()
    if issue == "duplicate":
        rows[1] = rows[0]
    if issue == "swapped":
        rows[0]["key"], rows[1]["key"] = rows[1]["key"], rows[0]["key"]
    if issue == "cost":
        rows[0]["usage"]["micro_cny"] += 1
    files[path] = "\n".join(map(json.dumps, rows)).encode()
    with pytest.raises(ar.InvalidArchive):
        ar.build(entry, files)


@pytest.mark.parametrize(
    "url,path",
    [
        (P2, "examples/benchmark/reliability-02/airing.jsonl"),
        (MATRIX, "examples/skill-packs/rental/dataset.jsonl"),
        (MATRIX, ar.BASE / "harness-matrix-02/direct.jsonl"),
        (SIM, ar.BASE / "skill-reliability-01/fund-election/summary.json"),
    ],
)
def test_mismatched_inputs_ledgers_and_checks(client, monkeypatch, url, path):
    original = ar.data

    def changed(key):
        return original(key) + (b" " if str(key) == str(path) else b"")

    monkeypatch.setattr(ar, "data", changed)
    assert client.get(url).status_code == 409


@pytest.mark.parametrize("url", [P2, MATRIX, SIM])
def test_public_detail_includes_bound_input_and_no_gold(client, url):
    rows = client.get(url + "/export").json()["trials"]
    for trial in rows:
        assert "expected" not in trial and "answer_sha" not in trial
        source = json.dumps(trial["input"], ensure_ascii=False, indent=2)
        assert ar.fingerprint([trial["prompt"], source]) == trial["input_sha"]
        if trial["execution"]:
            assert ar.digest(trial["answer"].encode()) == trial["file_sha256"]
