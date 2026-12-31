"""Offline native Pi through SkillEvaluator + Harbor. Preserve the frozen OpenCode replay."""

import argparse
import os
import secrets
import sys
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import datetime
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.dimensions import Evidence, agent_evidence, evaluate
from packages.evaluation.skill_bundle import Bundle, lines
from scripts import pi_sandbox as pi
from scripts import skill_eval as cli
from scripts import skill_gateway as gw
from scripts import skill_runtime as rt
from scripts.skill_dimensions import check, file_issues, hashed
from scripts.skill_sandbox import Fixture, staged_rows


def plan_for(bundle, fixture=None):
    base = bundle.plan("simulation")
    modes = dict(base.context["execution_modes"])
    modes["D"] = {**modes["D"], "tools": ["read", "write"], "skill_access": "read_file"}
    context = {
        **base.context,
        "agent": "pi",
        "execution_modes": modes,
        "tools": {key: m["tools"] for key, m in modes.items()},
    }
    if fixture is not None:
        context["evidence_sha"] = hashed(fixture)
    return replace(base, context=context)


def fixtures_for(bundle, path):
    entries = [Fixture.model_validate(row) for row in lines(path)]
    result = {e.case: e for e in entries}
    check(len(entries) == len(result) and result.keys() == bundle.items.keys(), "fixture IDs")
    check(
        all(e.answer.strip() and len(e.answer.encode()) <= 4096 for e in entries), "invalid script"
    )
    return result


def job_id(bundle, arm, uid, i):
    return f"{bundle.name}-pi-{'with' if arm == 'B' else 'without'}-{uid}-attempt{i:03}"


def collect(bundle, work, usage, *, live=False, baseline=True):
    """Read actual Pi logs and the independent Harbor verifier, with no fallback scores."""
    label = bundle.config.business + "-B"
    latest = work / "output" / bundle.name / "latest"
    report = cli.load(latest / "result.json")
    check(set(report["agents"]) == {"pi"}, "wrong Harbor agent")
    records = []
    replies = {}
    calls = defaultdict(list)
    for call in usage:
        check(call["label"] == label and "cost" in call, "invalid Pi settlement")
        calls[call["job"]].append(call)
    for uid, case in bundle.items.items():
        for i in range(1, bundle.config.repeats + 1):
            for arm in "AB" if baseline else "B":
                job = job_id(bundle, arm, uid, i)
                (folder,) = (latest / "_harbor-jobs" / job).glob(uid + "__*")
                result = cli.load(folder / "result.json")
                check(result["reward_valid"] and not result.get("exception_info"), "Harbor failure")
                raw = (folder / "agent/pi.txt").read_bytes()
                events, reply = pi.trace(
                    raw,
                    job,
                    bundle.name,
                    uid,
                    bundle.skill if arm == "B" else None,
                    bundle.tasks[uid].input_json,
                )
                elapsed = datetime.fromisoformat(result["finished_at"]) - datetime.fromisoformat(
                    result["started_at"]
                )
                settled = calls.pop(job, [])
                check(
                    len(settled) == 1 + len({turn for _, turn in reply["actions"]}),
                    "Pi turn mismatch",
                )
                row = {
                    "business": bundle.config.business,
                    "arm": arm,
                    "case": uid,
                    "positive": case.should_trigger,
                    "repeat": i,
                    "events": events,
                    "error": None,
                    "blocked": [],
                    "seconds": round(elapsed.total_seconds(), 3),
                    "reward": cli.load(folder / "verifier/reward.json"),
                    "trace_sha": rt.sha(raw),
                    "calls": len(settled),
                    "input": sum(x["input"] for x in settled),
                    "output": sum(x["output"] for x in settled),
                    "micro_cny": sum(x["cost"] for x in settled),
                }
                records.append(row)
                replies[rt.trial_id(row)] = {
                    **reply,
                    "trace_sha": row["trace_sha"],
                    "file_sha256": (folder / "verifier/delivery.sha256").read_text().strip(),
                }
    check(not calls, "unmatched Pi charges")
    official = {
        k: report[k]
        for k in ("execution_status", "scored_attempts", "expected_attempts", "dataset_digest")
    }
    official["report_sha256"] = hashed(latest / "result.json")
    return {
        "mode": "live" if live else "simulated",
        "agent": {"pi": pi.VERSION},
        "official": {label: official},
        "versions": {label: hashed(work / bundle.name / "SKILL.md")},
        "records": records,
        "usage": usage,
        "failures": [],
    }, replies


def launch(root, work, name, count, repeats, token, port, baseline, log):
    check(version("skillevaluator") == "1.5.0" and version("harbor") == "0.27.0", "sandbox version")
    total = count * repeats * (2 if baseline else 1)
    (root / "home").mkdir()
    env = {
        "PATH": os.pathsep.join(
            (
                pi.stage_cli(root),
                str(Path(sys.executable).parent),
                "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
            )
        ),
        "LANG": "en_US.UTF-8",
        "HOME": str(root / "home"),
        "TMPDIR": str(root),
        "DO_NOT_TRACK": "1",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "SKILLEVALUATOR_LOCAL_SANDBOX": "require",
        "SKILLEVALUATOR_LOCAL_STRICT_READS": "1",
        "SKILLEVALUATOR_RUNTIME_DIR": str(root / "runtime"),
        "SKILL_EVAL_LLM_PROVIDER": "openai-compatible",
        "SKILL_EVAL_LLM_MODEL": gw.MODEL,
        "SKILL_EVAL_LLM_API_KEY": token,
        "SKILL_EVAL_LLM_BASE_URL": f"http://127.0.0.1:{port}/v1",
    }
    check(
        not rt.command(work, env, f"validate {name} --harbor-contract --strict", log),
        "invalid dataset",
    )
    cmd = (
        f"evaluate {name} --agents pi --env-mode local --agent-model pi=openai/{gw.MODEL} "
        f"--n-attempts {repeats} --no-stop-on-pass --n-concurrent 4 --no-agent-runtime-preflight "
        f"--max-attempts-total {total} --results-dir output --harbor-keep-jobs --progress off"
    )
    if not baseline:
        cmd += " --skip-baseline"
    status = rt.command(work, env, cmd, log)
    check(
        status == 0 or (work / "output" / name / "latest" / "result.json").is_file(),
        "missing Harbor result",
    )


def run(bundle, fixture, out):
    check(
        bundle.config.model == gw.MODEL and bundle.config.grader == "strict_json",
        "unsupported pack",
    )
    plan = plan_for(bundle, fixture)
    fixtures = fixtures_for(bundle, fixture)
    jobs = {
        job_id(bundle, arm, uid, i): (uid, arm == "B")
        for arm in "AB"
        for uid in fixtures
        for i in range(1, plan.repeats + 1)
    }
    out.mkdir(parents=True)
    cli.save(out / "plan.json", asdict(plan))
    with TemporaryDirectory(dir="/private/tmp", prefix="lf-pi-") as tmp:
        root = Path(tmp)
        work = root / (bundle.config.business + "-B")
        rt.stage(work, bundle.name, bundle.skill, staged_rows(bundle), snapshot=True)
        limits = gw.Limits(5 * len(jobs), gw.CAP)
        with ThreadingHTTPServer(("127.0.0.1", 0), pi.Handler) as srv:
            srv.root, srv.label, srv.token = root, work.name, secrets.token_hex(24)
            srv.jobs, srv.skill, srv.fixtures = jobs, bundle.name, fixtures
            srv.job_pattern = gw.job_pattern(jobs)
            srv.ledger = gw.Ledger(root / "ledger.jsonl", limits)
            Thread(target=srv.serve_forever, daemon=True).start()
            try:
                launch(
                    root,
                    work,
                    bundle.name,
                    len(fixtures),
                    plan.repeats,
                    srv.token,
                    srv.server_port,
                    True,
                    out / "sandbox.log",
                )
            finally:
                srv.shutdown()
        usage, failures = rt.ledger(root / "ledger.jsonl", limits)
        check(not failures, "gateway failure")
        data, replies = collect(bundle, work, usage)
        cli.save(out / "agent.json", data)
        cli.save(out / "replies.json", replies)
    return score(bundle, out, fixture)


def replay(bundle, folder, fixture):
    result = score(bundle, folder, fixture)
    check(
        sorted(fingerprint(asdict(g)) for g in result[1])
        == sorted(map(fingerprint, cli.load(folder / "trials.json"))),
        "Pi trial drift",
    )
    return result


def score(bundle, folder, fixture):
    """Reconcile native IDs, then reuse the original file, route and field scorers."""
    plan = plan_for(bundle, fixture)
    check(
        fingerprint(asdict(plan)) == fingerprint(cli.load(folder / "plan.json")),
        "simulation plan mismatch",
    )
    data = cli.load(folder / "agent.json")
    replies = cli.load(folder / "replies.json")
    check(data.get("agent") == {"pi": pi.VERSION}, "wrong runtime")
    check(
        data["mode"] == "simulated" and not data["failures"] and not file_issues(bundle, folder),
        "invalid execution",
    )
    label = bundle.config.business + "-B"
    info = data["official"][label]
    check(
        info["execution_status"] == "succeeded"
        and info["expected_attempts"]
        == info["scored_attempts"]
        == len(data["records"])
        == len(replies)
        == len(bundle.items) * 2 * plan.repeats,
        "incomplete Pi jobs",
    )
    fixtures = fixtures_for(bundle, fixture)
    calls = defaultdict(list)
    for n, row in enumerate(data["usage"], 1):
        check(
            row["n"] == n
            and row["label"] == label
            and row["cost"] == row["input"] == row["output"] == 0,
            "invalid local usage",
        )
        calls[row["job"]].append(n)
    evidence = {}
    grades = list(cli.agent_rows(bundle, plan, data, replies, {}))
    for r in data["records"]:
        uid, arm, i = r["case"], r["arm"], r["repeat"]
        key = TrialKey(bundle.config.business, "execution", uid, i, {"A": "C", "B": "D"}[arm])
        ev = agent_evidence(r, replies.pop(rt.trial_id(r)), available=arm == "B")
        ev.call_numbers = calls.pop(job_id(bundle, arm, uid, i))
        check(
            len(ev.call_numbers) == r["calls"] == len(r["events"]) + 1
            and r["micro_cny"] == r["input"] == r["output"] == 0,
            "Pi ledger mismatch",
        )
        check(
            ev.answer == fixtures[uid].answer
            and (arm == "A" or bool(ev.route["loads"]) == fixtures[uid].load_skill),
            "fixture action mismatch",
        )
        evidence[key] = ev
    check(not calls and not replies, "orphan evidence")
    for key, contract in plan.expected():
        if key.candidate in ("A", "B"):
            answer = fixtures[key.case].answer
            evidence[key] = Evidence(answer)
            grades.append(bundle.score(key, contract, answer, source="text"))
    return plan, grades, evidence, None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--simulate", type=Path, required=True)
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    pack = Bundle(args.pack)
    if args.replay:
        result = replay(pack, args.replay, args.simulate)
        args.out.mkdir(parents=True)
    else:
        result = run(pack, args.simulate, args.out)
    summary, _ = evaluate(*result[:3])
    check(summary["complete"], "incomplete assessment")
    cli.save(args.out / "dimensions.json", summary)
    cli.save(args.out / "trials.json", [asdict(g) for g in result[1]])
    print(summary["valid"], "/", summary["planned"])
