"""Exercise the real site API and a separate offline worker with a temporary database."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def verify(pack, mode, root, output):
    os.environ["LOOPFORGE_DATABASE_URL"] = f"sqlite:///{root}/test.sqlite"
    import secrets

    os.environ["LOOPFORGE_EVAL_AUTOSTART"] = "0"
    from apps.api.app.accounts import bootstrap
    from apps.api.app.core.database import SessionLocal

    credentials = {"username": "test", "password": secrets.token_urlsafe(24)}
    from fastapi.testclient import TestClient

    from apps.api.app.main import app
    from packages.evaluation.comparison import fingerprint
    from packages.evaluation.jobs import REQUIRED

    def post(client, endpoint, **payload):
        r = client.post("/api/" + endpoint, json=payload)
        if r.status_code not in (200, 202):
            raise RuntimeError(r.json()["detail"])
        return r.json()

    files = {f: (pack / f).read_text() for f in REQUIRED}
    if mode == "simulation" and (pack / "checks.yaml").is_file():
        files["checks.yaml"] = (pack / "checks.yaml").read_text()
    fixtures = (pack / "fixture.jsonl").read_text()
    with TestClient(app) as c:
        with SessionLocal() as db:
            bootstrap(db, **credentials)
        assert c.post("/api/auth/login", json=credentials).status_code == 200
        project = post(c, "projects", name="offline verification")
        preview = post(
            c,
            "evaluations/preview",
            project_id=project["id"],
            name=pack.name,
            mode=mode,
            files=files,
        )
        if mode == "imported":
            answers = {x["case"]: x["answer"] for x in map(json.loads, fixtures.splitlines())}
            fixtures = "\n".join(
                json.dumps({**row, "answer": answers[row["case"]]}) for row in preview["template"]
            )
        run = post(
            c,
            "evaluations/runs",
            plan_id=preview["plan_id"],
            seal=preview["seal"],
            evidence_jsonl=fixtures,
        )
        url = f"/api/runs/{run['run_id']}/evaluation"
        start = c.get(url + "/progress").json()
        assert start["state"] == "queued"
    worker = subprocess.run(
        [sys.executable, "-B", "-m", "apps.worker.evaluations", "--once"],
        env={k: os.environ[k] for k in ("PATH", "HOME", "LOOPFORGE_DATABASE_URL")},
        check=False,
    )
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json=credentials).status_code == 200
        end = c.get(url + "/progress").json()
        if worker.returncode or end["state"] != "completed":
            raise RuntimeError(end)
        exported = c.get(url + "/export").json()
        report = exported["report"]
        rows = exported["trials"]
        assert len(rows) == len({r["trial_id"] for r in rows}) == end["planned"] == report["valid"]
        assert report["source"] == mode and report["offline"] == {
            "external_calls": 0,
            "micro_cny": 0,
        }
        assert len(exported["comparisons"]) == 6
        assert all("expected" not in t for t in rows)
        agents = [t for t in rows if t["execution"]]
        if mode == "simulation":
            assert len(agents) * 2 == len(rows)
            assert all(t["execution"]["readback"] == "verified" for t in agents)
        events = c.get(url + "/events", headers={"Last-Event-ID": str(start["event_id"])})
        assert "completed" in events.text and "queued" not in events.text
        if output:
            output.mkdir(parents=True, exist_ok=False)
            (output / "export.json").write_text(
                json.dumps(exported, ensure_ascii=False, indent=2) + "\n"
            )
            (output / "events.txt").write_text(events.text)
        return {
            "business": report["businesses"][0],
            "mode": mode,
            "trials": len(rows),
            "agents": len(agents),
            "passed": {k: v["business"]["passed"] for k, v in report["overall"].items()},
            "check": report["offline_file_checks"].get(report["businesses"][0], {}).get("total"),
            "routing": report["overall"]["D"]["routing"],
            "offline": report["offline"],
            "manifest": preview["preview"]["manifest"],
            "runtime_sha": preview["preview"]["runtime_sha"],
            "export_sha": fingerprint(exported),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("--mode", choices=("simulation", "imported"), default="imported")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        result = verify(args.pack, args.mode, Path(tmp), args.out)
        summary = json.dumps(result, ensure_ascii=False, indent=2)
        if args.out:
            (args.out / "summary.json").write_text(summary + "\n")
        print(summary)
