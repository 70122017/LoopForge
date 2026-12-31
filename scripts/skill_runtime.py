"""Shared SkillEvaluator/Harbor staging, execution and evidence. No business or archive imports."""

import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

if __package__:
    from .skill_gateway import MODEL, PATHS
else:
    from skill_gateway import MODEL, PATHS

VERIFIER = Path(__file__).resolve().parents[1] / "examples/benchmark/skill-execution"


def stage(folder, name, document, rows, *, snapshot=False, guidance="", workspace_audit=False):
    """Only input bytes and instructions go in the workspace. The verifier owns the oracle."""
    target = folder / name
    evals = target / "evals"
    evals.mkdir(parents=True)
    (target / "SKILL.md").write_text(document)
    (evals / "config.yml").write_text("schema_version: 1\ngrading:\n  mode: custom_only\n")
    entries = []
    oracle = {}
    for uid, positive, task, raw, answer in rows:
        d = evals / "files" / uid
        d.mkdir(parents=True)
        (d / "request.json").write_bytes(raw)
        oracle[uid] = (sha(raw), answer)
        prompt = f"{task}读取 input/{uid}/request.json，将结果写到工作目录的 result.json，只写一个 JSON 对象。保持输入不变，不改其他文件。只使用相对路径和本地文件工具。"
        if guidance:
            prompt += "\n" + guidance
        entries.append(
            {
                "id": uid,
                "prompt": prompt,
                "should_trigger": positive,
                "expected_skill": name if positive else "",
                "expected_output": "One correct result.json with the requested fields and an unchanged input file.",
                "files": [f"evals/files/{uid}"],
            }
        )
    (evals / "evals.json").write_text(
        json.dumps({"skill_name": name, "evals": entries}, ensure_ascii=False, indent=2)
    )
    (evals / "grader.py").write_text(
        "CASES = "
        + repr(oracle)
        + "\n"
        + (VERIFIER / "grader.py").read_text()
        + ("\n" + (VERIFIER / "snapshot.py").read_text() if snapshot else "")
        + (
            f"\nWORKSPACE_SKILL = {(name, sha(document.encode()))!r}\n"
            + (VERIFIER / "workspace_snapshot.py").read_text()
            if workspace_audit
            else ""
        )
    )
    return name


def command(root, env, cmd, log):
    with log.open("a") as out:
        return subprocess.run(
            [sys.executable, "-m", "nvidia_local_gateway", "tier3", *cmd.split()],
            cwd=root,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=840,
        ).returncode


def evaluate(work, env, name, label, log, attempts, count, *, baseline=True):
    if command(work, env, f"validate {name} --harbor-contract --strict", log):
        raise RuntimeError(f"validate {label}")
    limit = attempts * count * (2 if baseline else 1)
    cmd = (
        f"evaluate {name} --agents opencode --env-mode local --agent-model opencode=openai/{MODEL} "
        f"--n-attempts {attempts} --no-stop-on-pass --n-concurrent 4 --no-agent-runtime-preflight --max-attempts-total {limit} "
        "--results-dir output --harbor-keep-jobs --progress off"
    )
    if not baseline:
        cmd += " --skip-baseline"
    rc = command(work, env, cmd, log)
    print(label, rc, flush=True)
    if rc and not (work / "output" / name / "latest" / "_harbor-jobs").exists():
        raise RuntimeError(f"evaluation {label}")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def evidence(path, skill, uid, body):
    events = []
    if path.is_file():
        for line in path.read_text().splitlines():
            if not line.startswith("{"):
                continue
            e = json.loads(line)
            if e["type"] != "tool_use":
                continue
            t = e["part"]
            state = t["state"]
            args = state.get("input", {})
            tool = t["tool"]
            file = args.get("filePath", "").removeprefix("./")
            source = f"input/{uid}/request.json"
            scope = (
                tool == "skill"
                and args.get("name") == skill
                or tool == "read"
                and file in (source, "result.json")
                or tool == "write"
                and file == "result.json"
            )
            record = {"tool": tool, "success": state["status"] == "completed", "allowed": scope}
            if tool == "skill":
                record["target"] = args.get("name") == skill
                record["body_verified"] = bool(body and body.strip() in state.get("output", ""))
            elif scope:
                record["file"] = file
                if tool == "write":
                    record["content"] = args.get("content", "")[:4096]
            events.append(record)
    return events


def ledger(path, limits=None):
    calls = {}
    failures = []
    for line in path.read_text().splitlines():
        e = json.loads(line)
        if "failure" in e:
            failures.append(e)
        elif "reserved" in e:
            if e["n"] != len(calls) + 1:
                raise ValueError("ledger order")
            calls[e["n"]] = e
        else:
            original = calls[e["n"]]
            if "cost" in original or e["cost"] != 2 * e["input"] + 8 * e["output"]:
                raise ValueError("incorrect usage")
            original.update(e)
    max_calls, cap = (limits.requests, limits.micro_cny) if limits else (480, 5_000_000)
    if len(calls) > max_calls or sum(c.get("cost", c["reserved"]) for c in calls.values()) > cap:
        raise ValueError("budget")
    return list(calls.values()), failures


def collect(root, live, *, arms, cases, repeats=2, limits=None):
    calls, failures = ledger(root / "ledger.jsonl", limits)
    records = []
    hashes = {}
    official = {}
    for n, spec in cases.items():
        name = spec["name"]
        for arm in arms:
            label = n + "-" + ("B" if arm == "A" else arm)
            work = root / label
            if arm != "A":
                hashes[label] = sha((work / name / "SKILL.md").read_bytes())
            body = (
                (work / name / "SKILL.md").read_text().split("\n---\n", 1)[1] if arm != "A" else ""
            )
            jobbase = work / "output" / name / "latest" / "_harbor-jobs"
            if label not in official:
                source = jobbase.parent / "result.json"
                if source.is_file():
                    result = json.loads(source.read_text())
                    official[label] = {
                        k: result[k]
                        for k in (
                            "execution_status",
                            "scored_attempts",
                            "expected_attempts",
                            "dataset_digest",
                        )
                    }
                    official[label]["report_sha256"] = sha(source.read_bytes())
                else:
                    official[label] = {"execution_status": "missing"}
            for uid, positive, *_ in spec["cases"]:
                for attempt in range(1, repeats + 1):
                    job = f"{name}-opencode-{'without' if arm == 'A' else 'with'}-{uid}-attempt{attempt:03}"
                    folders = list((jobbase / job).glob(f"{uid}__*"))
                    if len(folders) > 1:
                        raise ValueError("multiple jobs per attempt")
                    folder = folders[0] if folders else jobbase / "absent"
                    metrics = folder / "verifier/reward.json"
                    result = folder / "result.json"
                    log = folder / "agent/opencode.txt"
                    events = evidence(log, name, uid, body)
                    r = json.loads(result.read_text()) if result.is_file() else {}
                    score = json.loads(metrics.read_text()) if metrics.is_file() else {}
                    exception = r.get("exception_info") or {}
                    error = exception.get("exception_type")
                    if not error and (
                        not r.get("reward_valid")
                        or not {"input_preserved", "correct_file", "overall"} <= score.keys()
                    ):
                        error = "MissingVerification"
                    paid = [x for x in calls if x["job"] == job and x["label"] == label]
                    blocked = [
                        x["failure"] for x in failures if x["job"] == job and x["label"] == label
                    ]
                    if not paid or blocked:
                        error = error or "GatewayError"
                    seconds = None
                    if r.get("finished_at") and r.get("started_at"):
                        seconds = round(
                            (
                                datetime.fromisoformat(r["finished_at"])
                                - datetime.fromisoformat(r["started_at"])
                            ).total_seconds(),
                            3,
                        )
                    records.append(
                        {
                            "business": n,
                            "arm": arm,
                            "case": uid,
                            "positive": positive,
                            "repeat": attempt,
                            "events": events,
                            "error": error,
                            "blocked": blocked,
                            "seconds": seconds,
                            "reward": {
                                k: score.get(k)
                                for k in ("overall", "correct_file", "input_preserved")
                            },
                            "trace_sha": sha(log.read_bytes()) if log.is_file() else None,
                            "calls": len(paid),
                            "input": sum(x.get("input", 0) for x in paid),
                            "output": sum(x.get("output", 0) for x in paid),
                            "micro_cny": sum(x.get("cost", x["reserved"]) for x in paid)
                            if live
                            else 0,
                        }
                    )
    if sum(x["calls"] for x in records) != len(calls):
        raise ValueError("unattributed calls")
    return {
        "mode": "deepseek" if live else "simulated",
        "official": official,
        "versions": hashes,
        "records": records,
        "usage": calls,
        "failures": failures,
    }


def trial_id(r):
    return "/".join(str(r.get(k, "")) for k in ("business", "arm", "case", "repeat"))


def final_text(log):
    """Only the completed final message, never an earlier progress report."""
    events = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
    if not events or events[-1]["type"] != "step_finish":
        return None
    last = events[-1]["part"]
    if last.get("reason") != "stop" or not last.get("messageID"):
        return None
    parts = [
        e["part"]["text"]
        for e in events
        if e["type"] == "text" and e["part"].get("messageID") == last["messageID"]
    ]
    return "\n".join(parts).strip() or None


def read_contents(output):
    """Recover only complete reads from OpenCode. One trailing line break is stripped."""
    match = re.search(
        r"<content>\n(.*?)\n\n\(End of file - total (\d+) lines?\)\n</content>\s*$",
        output,
        re.DOTALL,
    )
    if match:
        lines = match[1].split("\n")
        if len(lines) == int(match[2]) and all(
            v.startswith(f"{i}: ") for i, v in enumerate(lines, 1)
        ):
            return "\n".join(v.split(": ", 1)[1] for v in lines)
    return None


def action_evidence(log, *, input_path=None):
    """Keep message boundaries and digests of complete result reads, never local paths."""
    turns = {}
    actions = []
    reads = {}
    inputs = {}
    for line in log.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if event["type"] != "tool_use":
            continue
        part = event["part"]
        msg = part.get("messageID")
        if not msg:
            raise ValueError("missing tool message")
        actions.append([part["tool"], turns.setdefault(msg, len(turns) + 1)])
        state = part["state"]
        if part["tool"] != "read" or state["status"] != "completed":
            continue
        file = state["input"].get("filePath", "").removeprefix("./")
        if file not in ("result.json", input_path):
            continue
        raw = read_contents(state.get("output", ""))
        if raw is not None:
            target = reads if file == "result.json" else inputs
            target[str(len(actions) - 1)] = sha(raw.encode())
    evidence = {"actions": actions, "read_digests": reads}
    if input_path is not None:
        evidence["input_digests"] = inputs
    return evidence


def capture(root, receipts, *, cases, include_actions=False, initial=None):
    """Join by trial identity and the SHA of the original OpenCode log."""
    replies = {}
    for r in receipts["records"]:
        task, arm, uid = r["business"], r["arm"], r["case"]
        name = cases[task]["name"]
        label = task + ("-C" if arm == "C" else "-B")
        jobs = root / label / "output" / name / "latest" / "_harbor-jobs"
        job = f"{name}-opencode-{'without' if arm == 'A' else 'with'}-{uid}-attempt{r['repeat']:03}"
        if not r["trace_sha"]:
            continue
        (folder,) = (jobs / job).glob(uid + "__*")
        raw = (folder / "agent/opencode.txt").read_bytes()
        if sha(raw) != r["trace_sha"]:
            raise ValueError("log changed: " + trial_id(r))
        reply = final_text(raw.decode())
        if reply and PATHS.search(reply):
            raise ValueError("unsafe final text")
        snapshot = folder / "verifier/delivery.sha256"
        replies[trial_id(r)] = {
            "trace_sha": r["trace_sha"],
            "final_text": reply,
            "file_sha256": snapshot.read_text().strip() if snapshot.is_file() else None,
        }
        if include_actions:
            source = f"input/{uid}/request.json" if initial is not None else None
            replies[trial_id(r)].update(action_evidence(raw.decode(), input_path=source))
        if initial is not None:
            replies[trial_id(r)]["initial"] = initial[job]
            replies[trial_id(r)]["workspace"] = json.loads(
                (folder / "verifier/workspace.json").read_text()
            )
    return replies
