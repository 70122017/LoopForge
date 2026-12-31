"""Run the original and frozen Skill using NVIDIA Tier 3 and Harbor."""

import argparse
import hashlib
import json
import secrets
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from threading import Thread

if __package__:
    from . import skill_delivery
    from . import skill_runtime as runtime
    from .probe_nvidia_local import local_env
    from .skill_gateway import ENDPOINT, PATHS, Handler, Ledger
    from .skill_report import collect, save
else:
    import skill_delivery
    import skill_runtime as runtime
    from probe_nvidia_local import local_env
    from skill_gateway import ENDPOINT, PATHS, Handler, Ledger
    from skill_report import collect, save

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "examples/benchmark/skill-execution"
SOURCE = ROOT / "docs/checkpoints/2026-12-28/skillopt-matched-01/frozen.json"
CASES = json.loads((DATA / "cases.json").read_text())
VERSIONS = {"B": "original", "C": "official-final"}
MODEL = "deepseek-flash"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def input_bytes(spec, positive, text):
    src = {"记录": text}
    if positive:
        src["口径"] = spec["policy"]
    return json.dumps(src, ensure_ascii=False, indent=2).encode()


def skill_document(n, arm):
    spec = CASES[n]
    body = json.loads(SOURCE.read_text())[n][VERSIONS[arm]]
    return f"---\nname: {spec['name']}\ndescription: {spec['description']}\n---\n\n" + body


def build(folder, n, arm, *, snapshot=False, cases=CASES, guidance=""):
    if (
        sha(SOURCE.read_bytes())
        != "2f41c2456f2fd781cf9e8c5524d06ab5981f3981547312e144abf7b575952a6d"
    ):
        raise ValueError("frozen source changed")
    spec = cases[n]
    rows = (
        (uid, positive, task, input_bytes(spec, positive, text), answer)
        for uid, positive, task, text, answer in spec["cases"]
    )
    return runtime.stage(
        folder, spec["name"], skill_document(n, arm), rows, snapshot=snapshot, guidance=guidance
    )


def simulate(body, cases=CASES):
    messages = body["messages"]
    available = {t["function"]["name"] for t in body.get("tools", [])}
    used = {c["function"]["name"] for m in messages for c in m.get("tool_calls", [])}
    text = str(messages)
    for spec in cases.values():
        for uid, positive, _, _, answer in spec["cases"]:
            path = f"input/{uid}/request.json"
            if path not in text:
                continue
            steps = []
            if positive and f"<name>{spec['name']}</name>" in text + str(body.get("tools", [])):
                steps.append(("skill", {"name": spec["name"]}))
            steps += [
                ("read", {"filePath": path}),
                (
                    "write",
                    {"filePath": "result.json", "content": json.dumps(answer, ensure_ascii=False)},
                ),
            ]
            for tool, args in steps:
                if tool in available and tool not in used:
                    return {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": f"call_{len(messages)}",
                                "type": "function",
                                "function": {"name": tool, "arguments": json.dumps(args)},
                            }
                        ]
                    }
    return {"content": "Done."}


def run(root, server, arms, attempts, out, cases=CASES, guidance=""):
    env = local_env(root, server)
    for label in arms:
        n, arm = label.split("-")
        work = root / label
        name = build(work, n, arm, snapshot=True, cases=cases, guidance=guidance)
        server.label = label
        runtime.evaluate(
            work,
            env,
            name,
            label,
            out / (label + ".log"),
            attempts,
            len(cases[n]["cases"]),
            baseline=arm == "B",
        )


def mock(data):
    return {
        "choices": [{"message": simulate(data)}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
    }


def mock_workspace(data):
    """Exercise the Harbor aliases at the gateway, including the three interrupted jobs."""
    result = mock(data)
    for call in result["choices"][0]["message"].get("tool_calls", []):
        fn = call["function"]
        if fn["name"] in ("read", "write"):
            args = json.loads(fn["arguments"])
            args["filePath"] = "/workspace/" + args["filePath"]
            fn["arguments"] = json.dumps(args)
    return result


def execute(out, answer, *, labels=None, limits=None, cases=CASES, guidance=""):
    out.mkdir(mode=0o700)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.token = secrets.token_hex(24)
        server.root = out
        server.answer = answer
        server.ledger = Ledger(out / "ledger.jsonl", limits)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            run(
                out,
                server,
                labels or ["rental-B", "airing-C", "rental-C", "airing-B"],
                2,
                out,
                cases,
                guidance,
            )
        finally:
            server.shutdown()


ARCHIVE = ROOT / "docs/checkpoints/2026-12-28/skill-execution-01"


def checked_offline(folder):
    report = collect(folder, False)
    if any(v["execution_status"] != "succeeded" for v in report["official"].values()):
        raise ValueError("official simulation incomplete")
    if report["failures"] or len(report["records"]) != 48:
        raise ValueError("incomplete mock")
    for row in report["records"]:
        expected = ["read", "write"]
        if row["positive"] and row["arm"] != "A":
            expected.insert(0, "skill")
        if (
            row["error"]
            or row["reward"]["overall"] != 1
            or [e["tool"] for e in row["events"]] != expected
            or not all(
                e["success"] and e["allowed"] and e.get("body_verified", True)
                for e in row["events"]
            )
        ):
            raise ValueError((row["case"], row["arm"], row["repeat"], "failed offline check"))
    return report


def manifest():
    files = [
        DATA / "cases.json",
        DATA / "grader.py",
        SOURCE,
        ROOT / "scripts/nvidia_local_gateway.py",
    ]
    return {str(f.relative_to(ROOT)): sha(f.read_bytes()) for f in files}


RECHECK = ARCHIVE.with_name("skill-execution-02")
REPAIRED = ARCHIVE.with_name("skill-gateway-offline-01")


def recheck_plan():
    original = json.loads((ARCHIVE / "live/receipts.json").read_text())
    tested = json.loads((REPAIRED / "receipts.json").read_text())
    if not (
        tested["manifest"] == original["manifest"] == manifest()
        and original["mode"] == "deepseek"
        and tested["mode"] == "simulated"
        and tested["simulation"] == "virtual_workspace_paths"
        and not tested["failures"]
        and len(tested["records"]) == 48
        and all(not r["error"] and r["reward"]["overall"] == 1 for r in tested["records"])
        and tested["framework"] == original["framework"]
        and tested["versions"] == original["versions"]
        and tested["official"].keys() == original["official"].keys()
        and sum(v["scored_attempts"] for v in tested["official"].values()) == 48
        and all(
            v["execution_status"] == "succeeded"
            and v["dataset_digest"] == original["official"][k]["dataset_digest"]
            for k, v in tested["official"].items()
        )
    ):
        raise ValueError("recheck preflight mismatch")
    return {
        "manifest": manifest(),
        "delivery": {name: sha((DATA / name).read_bytes()) for name in ("reply.py", "snapshot.py")},
        "scripts": {
            name: sha((ROOT / "scripts" / name).read_bytes())
            for name in (
                "skill_gateway.py",
                "skill_execution.py",
                "probe_nvidia_local.py",
                "skill_report.py",
                "skill_delivery.py",
            )
        },
        "versions": tested["versions"],
        "framework": tested["framework"],
        "datasets": {k: v["dataset_digest"] for k, v in tested["official"].items()},
        "model": MODEL,
        "attempts": 48,
        "requests": 480,
        "micro_cny": 5000000,
    }


def real(out, preflight):
    import httpx
    from dotenv import dotenv_values

    if RECHECK.exists() or out.exists():
        raise ValueError("this recheck is single-use")
    plan = recheck_plan()
    if preflight != sha(json.dumps(plan, sort_keys=True).encode()):
        raise ValueError("scope drift")
    key = dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
    if not key:
        raise ValueError("missing project key")
    with httpx.Client(trust_env=False, timeout=65, follow_redirects=False) as client:

        def answer(data):
            raw = json.dumps(data, ensure_ascii=False)
            if key in raw or PATHS.search(raw):
                raise ValueError("local data")
            resp = client.post(ENDPOINT, json=data, headers={"Authorization": "Bearer " + key})
            resp.raise_for_status()
            return resp.json()

        RECHECK.mkdir()
        (RECHECK / "started.json").write_text(json.dumps(plan, indent=2) + "\n")
        execute(out, answer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--recheck-sha")
    modes.add_argument(
        "--mock-workspace",
        action="store_true",
        help="Offline only. Simulate /workspace tool paths on all trials.",
    )
    args = parser.parse_args()
    out = args.out.resolve()
    if out.parent != Path("/private/tmp") or not out.name.startswith("lf-skill-"):
        raise ValueError("use an isolated /private/tmp/lf-skill-* folder")
    if version("skillevaluator") != "1.5.0" or version("harbor") != "0.27.0":
        raise ValueError("unexpected versions")
    live = bool(args.recheck_sha)
    if live:
        real(out, args.recheck_sha)
    else:
        execute(out, mock_workspace if args.mock_workspace else mock)
    result = collect(out, True) if live else checked_offline(out)
    if PATHS.search(json.dumps(result, ensure_ascii=False)):
        raise ValueError("unsafe export")
    if args.mock_workspace:
        result["simulation"] = "virtual_workspace_paths"
    result["manifest"] = manifest()
    result["framework"] = {
        "skillevaluator": version("skillevaluator"),
        "harbor": version("harbor"),
        "opencode": "1.19.5",
    }
    destination = RECHECK / "live" if live else out / "export"
    print(save(result, destination)["all"])
    skill_delivery.export(
        destination / "receipts.json", skill_delivery.capture(out, result), destination / "delivery"
    )
    print(sha(json.dumps(manifest(), sort_keys=True).encode()))
    if any(v["execution_status"] != "succeeded" for v in result["official"].values()):
        raise SystemExit("Official evaluation incomplete. See the archived trial records.")
