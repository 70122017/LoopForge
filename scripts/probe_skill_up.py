"""Offline integration check for skill-up 0.17.0. All model outputs are test fixtures."""

import argparse
import json
import os
import shlex
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
DATA = ROOT / "examples/benchmark"
STUDY = DATA / "minutes_study"
SKILL = Path(".dsh/skills/check-evidence/SKILL.md")
ARMS = {"C": None, "D": "v1", "E": "v2"}
CASES = ("dev01", "dev02", "dev03")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("x", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def prompt(cid):
    task = read(STUDY / "dev.json")
    return (DATA / "p0.md").read_text() + "\n" + task["rules"] + "\n" + task["cases"][cid]


def scripted_reply(cid, arm):
    # Inject one fix AND one regression at equal total score. No gold file in this path.
    responses = {
        "dev01": (186000, 174000, "confirmed"),
        "dev02": (97500, None, "pending") if arm == "E" else (97500, 88000, "confirmed"),
        "dev03": (65000 if arm == "E" else 81000, 76000, "confirmed"),
    }
    initial, agreed, status = responses[cid]
    return json.dumps({"initial_price": initial, "agreed_price": agreed, "status": status})


def engine(arm, input_file, evidence):
    from scripts.probe_minutes_skill import check, run_scripted

    if version("deepseek-harness-sdk") != "0.3.0rc2":
        raise RuntimeError("Use deepseek-harness-sdk==0.3.0rc2")
    session = read(input_file)
    cid = session["case_id"]
    if cid not in CASES or session["messages"] != [{"role": "user", "content": prompt(cid)}]:
        raise ValueError("Unexpected session input")
    expected = (DATA / "skills" / (ARMS[arm] or "v1") / "SKILL.md").read_text()
    if SKILL.exists() != bool(ARMS[arm]) or (SKILL.exists() and SKILL.read_text() != expected):
        raise ValueError("Skill-up installed unexpected files")
    reply = scripted_reply(cid, arm)
    row = run_scripted(
        arm, expected, session["messages"][0]["content"], reply, installed_workspace=Path.cwd()
    )
    row["verified"] = check(row)
    write(evidence / f"{cid}.json", row)
    if not row["verified"]:
        raise RuntimeError("Harness delivery check failed")
    # check() requires an exact match between the SDK's final_response and reply.
    print(json.dumps({"exit_code": 0, "final_message": reply}))


def judge(cid, message):
    from packages.benchmark.grading import grade

    try:
        answer = json.loads(message)
    except ValueError:
        answer = None
    return grade(
        {"public": {"task_type": "minutes"}},
        {"expected": read(STUDY / "dev_keys.json")[cid]},
        "direct",
        {"status": "ok", "answer": answer, "tool_calls": []},
    )


def suite(root, arm):
    # JSON is a YAML subset, so no optional YAML library is required.
    skills = []
    if ARMS[arm]:
        text = (DATA / "skills" / ARMS[arm] / "SKILL.md").read_text()
        (root / "SKILL.md").write_text(text)
        skills.append({"source": "local_path", "path": ".", "target": str(SKILL.parent)})
    files = []
    for cid in CASES:
        files.append(f"evals/cases/{cid}.yaml")
        script = f"evals/judge-{cid}.sh"
        write(
            root / files[-1],
            {
                "id": cid,
                "title": f"Scripted transport fixture {cid}",
                "input": {"prompt": prompt(cid)},
                "judge": {"type": "script", "script_path": script, "timeout_seconds": 10},
            },
        )
        cmd = shlex.join([sys.executable, str(HERE), "judge", cid])
        (root / script).write_text(f"#!/bin/sh\nexec {cmd}\n")
    config = root / "evals/eval.yaml"
    write(
        config,
        {
            "schema_version": "v1alpha1",
            "environment": {"type": "none"},
            "skills": skills,
            "engine": {
                "name": "scripted-dsh",
                "custom": {
                    "transport": "local",
                    "response_format": "session_result",
                    "local": {
                        "command": sys.executable,
                        "cwd": "${workspace}",
                        "args": [
                            str(HERE),
                            "engine",
                            arm,
                            "${input_file}",
                            str(root.parent / "evidence"),
                        ],
                        "input_file": "inputs/session.json",
                    },
                },
            },
            "cases": {
                "files": files,
                "defaults": {"timeout_seconds": 45, "max_turns": 3},
                "parallelism": 1,
            },
            "report": {"formats": ["json", "html"]},
        },
    )
    return config


def verify_comparison(comparison):
    # The CLI also exits nonzero on errors. Verify the actual gate and both changes.
    (delta,) = comparison["comparisons"]
    changes = {
        group: [row["case_id"] for row in delta["cases"][group]]
        for group in ("fixed", "regressed", "unchanged")
    }
    if (
        comparison["gates"]["passed"] is not False
        or delta["coverage"] != {"shared": 3, "added": 0, "removed": 0}
        or changes != {"fixed": ["dev02"], "regressed": ["dev03"], "unchanged": ["dev01"]}
        or delta["run"]["delta"]["pass_count"] != 0
    ):
        raise ValueError("Expected a blocked regression at equal pass counts")
    return changes


def run(cli, out, sdk):
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    home = out / "home"
    home.mkdir()
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "en_US.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if sdk:
        env["PYTHONPATH"] = str(sdk.resolve(strict=True))

    def invoke(*args, allowed=(0,)):
        result = subprocess.run(
            [cli, *args], cwd=out, env=env, capture_output=True, text=True, timeout=160, check=False
        )
        if result.returncode not in allowed:
            raise RuntimeError(result.stdout + result.stderr)
        return result

    if invoke("--version").stdout.strip() != "skill-up version 0.17.0":
        raise RuntimeError("Expected skill-up 0.17.0")
    reports = {}
    matrix = {}
    for arm in ARMS:
        root = out / arm / "suite"
        root.mkdir(parents=True)
        config = suite(root, arm)
        invoke("validate", config)
        result = invoke("run", config, "--output-dir", root.parent / "report", allowed=(0, 1))
        (root.parent / "run.log").write_text(result.stdout + result.stderr)
        report = root.parent / "report/iteration-1/result.json"
        if not report.is_file():
            raise RuntimeError("No result.json. See " + str(root.parent / "run.log"))
        reports[arm] = report
        rows = read(report)["case_results"]
        matrix[arm] = {r["case_id"]: r["status"] for r in rows}
        expected = {
            cid: "FAIL" if cid == ("dev03" if arm == "E" else "dev02") else "PASS" for cid in CASES
        }
        if len(rows) != len(CASES) or matrix[arm] != expected or result.returncode != 1:
            raise RuntimeError(f"Unexpected result for {arm}: {matrix[arm]}. See {report}")
        for row in rows:
            cid = row["case_id"]
            (assertion,) = row["grading"]["assertion_results"]
            if json.loads(assertion["evidence"]) != judge(cid, row["response"]):
                raise RuntimeError("Skill-up report differs from the LoopForge judge")
            if not read(root.parent / "evidence" / f"{cid}.json")["verified"]:
                raise RuntimeError("Missing delivery evidence")
        print(arm, matrix[arm], flush=True)
    compare = [
        "compare",
        reports["D"],
        reports["E"],
        "--baseline-label",
        "Scripted v1",
        "--candidate-label",
        "Scripted v2",
    ]
    invoke(*compare, "--format", "html", "--output", out / "compare.html")
    gate = invoke(
        *compare,
        "--format",
        "json",
        "--output",
        out / "compare.json",
        "--fail-on-regression",
        allowed=(1,),
    )
    summary = {
        "source": "local_scripted_model",
        "statuses": matrix,
        "changes": verify_comparison(read(out / "compare.json")),
        "regression_exit_code": gate.returncode,
    }
    write(out / "verified.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", required=True, type=Path)
    parser.add_argument("--sdk", type=Path, help="Optional isolated Python SDK directory")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    run(args.cli.resolve(strict=True), args.out.resolve(), args.sdk)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    if sys.argv[1:2] == ["engine"]:
        engine(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
    elif sys.argv[1:2] == ["judge"]:
        score = judge(sys.argv[2], os.environ["EVAL_FINAL_MESSAGE"])
        print(json.dumps(score))
        raise SystemExit(0 if score["passed"] and os.environ["EVAL_EXIT_CODE"] == "0" else 1)
    else:
        main()
