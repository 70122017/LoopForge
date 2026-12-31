"""One bounded, opt-in Skill revision. Preview by default. No live model as judge."""

import argparse
import difflib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from time import monotonic

import httpx

from scripts.probe_skill_up import write

from .grading import grade, valid_answer
from .materials import canonical, digest, load, unique_object
from .minutes_pilot import ENDPOINT, EXAMPLES, MODEL, ROOT, STUDY, estimate

PUBLIC_SHA = "55fdd91fd51b3e7a65ad4de0a8ba4dd26fa697fd1ed34411627112558d6e2f77"
UPPER_SHA = "850f8437e4c46edce3d05b81d3cc299d429919ec6b878b0b5b06903572462146"
CAP = 37
FIELDS = ("initial_price", "agreed_price", "status")
RULE = "开发集和验收集均无逐题退化，且验收集全字段通过数严格上升才推荐复核。其余保留原版。"
SYSTEM = "你在核对一份虚构记录。按以下已加载的 Skill 和题面要求，仅返回 JSON。\n"


def material():
    cfg, cases, keys = (
        load(STUDY / f"{p}.json") for p in ("skill_cycle", "review_cases", "review_keys")
    )
    original = (EXAMPLES / "skills/v1/SKILL.md").read_text()
    if digest([cfg, cases, keys, original]) != PUBLIC_SHA:
        raise ValueError("Unapproved experiment material")
    if set(cfg["dev"]) & set(cfg["holdout"]) or (len(cfg["dev"]), len(cfg["holdout"])) != (8, 10):
        raise ValueError("Unexpected experiment split")
    sets = {}
    for split in ("dev", "holdout"):
        jobs = {}
        for cid, raw in cfg[split].items():
            draft = dict(zip(FIELDS, raw, strict=True))
            target = keys[cid]["expected"]
            if (
                not valid_answer("minutes", draft)
                or not valid_answer("minutes", target)
                or draft == target
            ):
                raise ValueError("Invalid audit pair")
            task = f"{cfg['instruction']}\n纪要：{cases[cid]}\n待核对草稿：{canonical(draft)}"
            jobs[cid] = (task, target)
        sets[split] = jobs
    return original, sets


def score(message, key):
    try:
        ans = json.loads(message, object_pairs_hook=unique_object)
        if not valid_answer("minutes", ans):
            ans = None
    except (ValueError, TypeError):
        ans = None
    return grade(
        {"public": {"task_type": "minutes"}},
        {"expected": key},
        "direct",
        {"status": "ok", "answer": ans, "tool_calls": []},
    )


def body(text):
    return text.split("---", 2)[2].strip()


def optimizer_input(original, dev, results, upper):
    if set(results) != set(dev) or set(dev) != set(load(STUDY / "skill_cycle.json")["dev"]):
        raise ValueError("Only the complete development split may reach the optimizer")
    if digest(upper) != UPPER_SHA:
        raise ValueError("Unverified skill-upper")
    step = upper.decode().split("### Step 8: ", 1)[1].split("## Command quick reference", 1)[0]
    failures = []
    for cid, (prompt, expected) in dev.items():
        row = results[cid]
        if not row["passed"]:
            failures.append(
                {"id": cid, "input": prompt, "actual": row["answer"], "correction": expected}
            )
    system = (
        "你是 skill-upper 中负责提出一次修订的步骤。宿主负责运行、评估、冻结和验收。"
        "只允许改写正文，保留原适用范围包括行情，不写元数据。只根据开发反馈提出最小可复用修改。"
        "如无失败，可精简或澄清现有场景分工以供对照，明确说明没有观测到错误，不要假设模型犯错。"
        "不写题号、数值、具体样例、文件路径、命令、答案或数字编号。输出 JSON，先给 diagnosis 字符串，再给 body 中文纯文本，正文最多 260 字。\n"
        + step
    )
    return system, canonical(
        {"original": original, "development_count": len(dev), "failures": failures}
    )


def candidate(original, message):
    obj = json.loads(message, object_pairs_hook=unique_object)
    new = obj["body"].strip()
    if (
        not new
        or len(new) > 260
        or not isinstance(obj["diagnosis"], str)
        or re.search(r"---|```|\d|https?://|/Users/|\.env|api.key|执行命令", new, re.IGNORECASE)
    ):
        raise ValueError("Rejected unsafe or over-specific candidate")
    header = original.split("---", 2)[1]
    return f"---{header}---\n{new}\n", obj["diagnosis"]


def compare(before, after):
    if not before or set(before) != set(after):
        raise ValueError("Incomplete pair coverage")
    return {
        "pairs": len(before),
        "original": sum(r["passed"] for r in before.values()),
        "candidate": sum(r["passed"] for r in after.values()),
        "fixed": [k for k in before if after[k]["passed"] and not before[k]["passed"]],
        "regressed": [k for k in before if before[k]["passed"] and not after[k]["passed"]],
    }


def promote(dev, holdout):
    return (
        not dev["regressed"]
        and not holdout["regressed"]
        and holdout["candidate"] > holdout["original"]
    )


class Budget:
    """Persistent, single-use call slots. Never retransmit a failed or ambiguous request."""

    def __init__(self, out, client):
        self.out = out
        self.client = client
        self.started = monotonic()
        self.stopped = False
        (out / "calls").mkdir(exist_ok=True)

    def ask(self, slot, system, user):
        rewrite = slot == "rewrite"
        limit = 1200 if rewrite else 256
        payload = {
            "model": MODEL,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": limit,
            "thinking": {"type": "disabled"},
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        if len(canonical(payload).encode()) > (15000 if rewrite else 3500):
            raise ValueError("Oversized input")
        base = self.out / "calls"
        path = base / f"{slot}.json"
        fingerprint = digest(payload)
        if path.exists():
            row = load(path)
            if row["hash"] != fingerprint:
                raise ValueError("Changed slot")
            return row["message"]
        if (
            self.stopped
            or monotonic() - self.started > 900
            or len(list(base.glob("*.attempt"))) >= CAP
        ):
            raise RuntimeError("Budget closed")
        start = monotonic()
        (base / f"{slot}.attempt").touch(exist_ok=False)
        if self.client is None:
            message = (
                canonical({"diagnosis": "offline plumbing", "body": "核实交易证据并复查行情邻居。"})
                if rewrite
                else user.split("待核对草稿：")[-1]
            )
            usage = None
            model = "offline"
            cost = 0
        else:
            self.stopped = True
            res = self.client.post(ENDPOINT, json=payload)
            res.raise_for_status()
            data = res.json()
            choice = data["choices"][0]
            if choice["finish_reason"] != "stop":
                raise RuntimeError("Incomplete answer")
            message = choice["message"]["content"]
            usage = {
                k: data["usage"].get(k)
                for k in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens")
            }
            inp, output, hit = usage.values()
            if not (
                0 < inp <= (16000 if rewrite else 4096)
                and 0 <= output <= limit
                and 0 <= (hit or 0) <= inp
            ):
                raise RuntimeError("Usage out of range")
            cost = estimate(1, inp, output)
            model = data["model"]
            if not isinstance(model, str) or not model.startswith("deepseek-"):
                raise RuntimeError("Unexpected provider")
            self.stopped = False
        write(
            path,
            {
                "hash": fingerprint,
                "message": message,
                "usage": usage,
                "peak_cny": cost,
                "model": model,
                "elapsed_ms": round((monotonic() - start) * 1000),
            },
        )
        return message


def broker(budget, name, jobs, text, token, events):
    # Rebuild the outgoing request exclusively from frozen inputs, never proxy SDK payloads.
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                if not hmac.compare_digest(self.headers.get("X-Cycle", ""), token):
                    raise ValueError("Invalid session")
                n = int(self.headers["Content-Length"])
                if not 0 < n <= 32768:
                    raise ValueError("Invalid payload")
                req = json.loads(self.rfile.read(n))
                cid = req["cid"]
                task, expected = jobs[cid]
                row = events.setdefault(cid, {})
                if self.path == "/complete" and not row:
                    if task != req["prompt"] or body(text) != req["body"]:
                        raise ValueError("Wrong task or Skill")
                    message = budget.ask(f"{name}-{cid}", SYSTEM + body(text), task)
                    row["message"] = message
                    answer = {"message": message}
                elif self.path == "/evidence" and "message" in row:
                    ev = req["evidence"]
                    if (
                        ev["skill_sha256"] != digest(text.encode())
                        or not ev["requests"][-1]["tool_returned_body"]
                    ):
                        raise ValueError("Missing loaded Skill")
                    row["evidence"] = ev
                    answer = {}
                elif (
                    self.path == "/grade" and "evidence" in row and row["message"] == req["message"]
                ):
                    answer = score(row["message"], expected)
                    row["grade"] = answer
                else:
                    raise ValueError("Invalid sequence")
                content = canonical(answer).encode()
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                RuntimeError,
                OSError,
                httpx.HTTPError,
            ) as exc:
                print(
                    name,
                    self.path,
                    type(exc).__name__,
                    getattr(getattr(exc, "response", None), "status_code", ""),
                    flush=True,
                )
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    return HTTPServer(("127.0.0.1", 0), Handler)


def invoke(args, scratch, *cmd, allow=(0,), env=None):
    # The worker can contact only localhost. No access to project keys, labels or reports.
    base = {
        "PATH": os.defpath,
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "PYTHONPATH": str(args.sdk),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "en_US.UTF-8",
        **(env or {}),
    }
    proc = subprocess.run(
        ["/usr/bin/sandbox-exec", "-f", str(scratch / "worker.sb"), str(args.cli), *cmd],
        cwd=scratch,
        env=base,
        capture_output=True,
        text=True,
        timeout=260,
        check=False,
    )
    if proc.returncode not in allow:
        raise RuntimeError((proc.stdout + proc.stderr)[-850:])
    return proc


def sandbox(scratch):
    (scratch / "worker.sb").write_text(f'''(version 1)
(allow default)
(deny network*)
(allow network-bind network-inbound network-outbound (local ip "localhost:*"))
(allow network-outbound (remote ip "localhost:*"))
(deny file-read* file-write* (subpath "{Path.home()}"))
(deny file-write* (subpath "/private/tmp"))
(allow file-write* (subpath "{scratch}"))
(allow file-write* (regex #"^/private/tmp/skill-up-judge-[0-9]+(/|$)"))
''')


def batch(args, budget, name, jobs, text):
    folder = args.out / name
    folder.mkdir(exist_ok=True)
    done = folder / "rows.json"
    if done.exists():
        rows = load(done)
        if set(rows) != set(jobs) or any(
            r["skill"] != digest(text.encode()) for r in rows.values()
        ):
            raise ValueError("Mismatched batch")
        return rows
    arm = "D" if name.endswith("original") else "E"
    events = {}
    token = secrets.token_hex(24)
    with (
        tempfile.TemporaryDirectory(dir="/private/tmp") as temp,
        broker(budget, name, jobs, text, token, events) as server,
    ):
        root = Path(temp)
        sandbox(root)
        worker = root / "minutes_cycle_agent.py"
        for file in (worker.name, "probe_minutes_skill.py"):
            shutil.copy(ROOT / "scripts" / file, root / file)
        skill = root / "check-evidence"
        skill.mkdir()
        (skill / "SKILL.md").write_text(text)
        files = []
        for cid, (prompt, _) in jobs.items():
            script = f"evals/grade-{cid}.sh"
            files.append(f"evals/cases/{cid}.yaml")
            write(
                skill / files[-1],
                {
                    "id": cid,
                    "title": f"Audit {cid}",
                    "input": {"prompt": prompt},
                    "judge": {"type": "script", "script_path": script, "timeout_seconds": 50},
                },
            )
            command = shlex.join([str(Path(sys.executable).resolve()), str(worker), "judge", cid])
            (skill / script).write_text(f"#!/bin/sh\nexec {command}\n")
        config = skill / "evals/eval.yaml"
        write(
            config,
            {
                "schema_version": "v1alpha1",
                "environment": {"type": "none"},
                "skills": [
                    {"source": "local_path", "path": ".", "target": ".dsh/skills/check-evidence"}
                ],
                "engine": {
                    "name": "forced-skill-dsh",
                    "custom": {
                        "transport": "local",
                        "response_format": "session_result",
                        "local": {
                            "command": str(Path(sys.executable).resolve()),
                            "cwd": "${workspace}",
                            "args": [str(worker), "${input_file}", arm],
                            "input_file": "inputs/session.json",
                        },
                    },
                },
                "cases": {
                    "files": files,
                    "defaults": {"timeout_seconds": 100, "max_turns": 3},
                    "parallelism": 2,
                },
                "report": {"formats": ["json"]},
            },
        )
        env = {"CYCLE_ID": token, "CYCLE_PORT": str(server.server_port)}
        invoke(args, root, "validate", config, env=env)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            proc = invoke(
                args, root, "run", config, "--output-dir", root / "reports", allow=(0, 1), env=env
            )
        finally:
            server.shutdown()
            thread.join()
        result = root / "reports/iteration-1/result.json"
        if not result.exists() or any(
            r["status"] not in {"PASS", "FAIL"} for r in load(result)["case_results"]
        ):
            print((proc.stdout + proc.stderr).replace(token, "[local]")[-1600:], flush=True)
            raise RuntimeError(f"Incomplete batch {name}")
        report = load(result)
        if len(report["case_results"]) != len(jobs) or set(events) != set(jobs):
            raise ValueError("Incomplete evidence")
        rows = {}
        for r in report["case_results"]:
            cid = r["case_id"]
            ev = events[cid]
            verdict = ev["grade"]
            if (
                r["response"] != ev["message"]
                or (r["status"] == "PASS") != verdict["passed"]
                or json.loads(r["grading"]["assertion_results"][0]["evidence"]) != verdict
            ):
                raise ValueError("Unmatched grade")
            rows[cid] = {
                **verdict,
                "skill": ev["evidence"]["skill_sha256"],
                "observed": ev["evidence"]["requests"],
                "answer": json.loads(ev["message"])
                if verdict["reason"] != "format_error"
                else None,
            }
        shutil.copy(result, folder / "result.json")
        write(done, rows)
        print(name, len(rows), "passed", sum(r["passed"] for r in rows.values()), flush=True)
        return rows


def compare_files(args, split, old, new):
    delta = compare(old, new)
    with tempfile.TemporaryDirectory(dir="/private/tmp") as temp:
        root = Path(temp)
        sandbox(root)
        for tag in ("original", "candidate"):
            shutil.copy(args.out / f"{split}-{tag}/result.json", root / f"{tag}.json")
        cmd = [
            "compare",
            "original.json",
            "candidate.json",
            "--baseline-label",
            "Original",
            "--candidate-label",
            "Candidate",
        ]
        for fmt in ("json", "html"):
            invoke(args, root, *cmd, "--format", fmt, "--output", f"compare.{fmt}")
            shutil.copy(root / f"compare.{fmt}", args.out / f"{split}-compare.{fmt}")
        diff = load(root / "compare.json")["comparisons"][0]
        for key in ("fixed", "regressed"):
            if sorted(item["case_id"] for item in diff["cases"][key]) != sorted(delta[key]):
                raise ValueError("Comparison mismatch")
    return delta


def run(args, client):
    upper = args.upper.read_bytes()
    if digest(upper) != UPPER_SHA:
        raise ValueError("Expected official v0.17.0 skill-upper")
    original, sets = material()
    with tempfile.TemporaryDirectory(dir="/private/tmp") as temp:
        sandbox(Path(temp))
        if invoke(args, Path(temp), "--version").stdout.strip() != "skill-up version 0.17.0":
            raise RuntimeError("Expected Skill-up 0.17.0")
    manifest = {
        "source": "live" if args.live else "offline",
        "model": MODEL,
        "materials": PUBLIC_SHA,
        "upper": UPPER_SHA,
        "skill": digest(original.encode()),
        "policy": RULE,
        "code": {
            p.name: digest(p.read_bytes())
            for p in [
                Path(__file__),
                ROOT / "scripts/minutes_cycle_agent.py",
                ROOT / "scripts/probe_minutes_skill.py",
                Path(__file__).with_name("grading.py"),
            ]
        },
        "max_requests": CAP,
        "temperature": 0,
        "splits": {k: list(v) for k, v in sets.items()},
    }
    args.out.mkdir(parents=True, exist_ok=args.resume)
    path = args.out / "manifest.json"
    if args.resume:
        if load(path) != manifest or (args.out / "summary.json").exists():
            raise ValueError("Incompatible or finished cycle")
    else:
        write(path, manifest)
    budget = Budget(args.out, client)
    before = batch(args, budget, "dev-original", sets["dev"], original)
    system, user = optimizer_input(original, sets["dev"], before, upper)
    proposal = budget.ask("rewrite", system, user)
    new, why = candidate(original, proposal)
    if new == original:
        raise ValueError("Identical proposal. Keep the original.")
    freeze = {
        "candidate": digest(new.encode()),
        "parent": digest(original.encode()),
        "feedback": [cid for cid, row in before.items() if not row["passed"]],
        "diagnosis": why,
    }
    if (args.out / "frozen.json").exists():
        if (
            freeze != load(args.out / "frozen.json")
            or new != (args.out / "candidate/SKILL.md").read_text()
        ):
            raise ValueError("Frozen version changed")
    else:
        for tag, value in (("original", original), ("candidate", new)):
            dest = args.out / tag / "SKILL.md"
            dest.parent.mkdir(exist_ok=True)
            dest.write_text(value)
        (args.out / "revision.diff").write_text(
            "".join(
                difflib.unified_diff(
                    original.splitlines(True), new.splitlines(True), "original", "candidate"
                )
            )
        )
        write(args.out / "frozen.json", freeze)
    print("Candidate frozen", freeze["candidate"], flush=True)
    after = batch(args, budget, "dev-candidate", sets["dev"], new)
    dev = compare_files(args, "dev", before, after)
    old = batch(args, budget, "holdout-original", sets["holdout"], original)
    trial = batch(args, budget, "holdout-candidate", sets["holdout"], new)
    holdout = compare_files(args, "holdout", old, trial)
    calls = {p.stem: load(p) for p in (args.out / "calls").glob("*.json")}
    if len(calls) != CAP or len(list((args.out / "calls").glob("*.attempt"))) != CAP:
        raise ValueError("Incomplete call ledger")
    summary = {
        "source": manifest["source"],
        "dev": dev,
        "holdout": holdout,
        "policy": RULE,
        "recommend_candidate": bool(args.live and promote(dev, holdout)),
        "external_requests": len(calls) if args.live else 0,
        "upper_calls": int(args.live),
        "models": sorted({c["model"] for c in calls.values()}),
        "usage": {
            k: sum((r["usage"] or {}).get(k) or 0 for r in calls.values())
            for k in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens")
        },
        "peak_cny_no_cache": round(sum(r["peak_cny"] for r in calls.values()), 8),
    }
    write(args.out / "summary.json", summary)
    print(canonical(summary), flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group()
    for flag in ("live", "smoke", "dry-run"):
        mode.add_argument("--" + flag, action="store_true")
    for name in ("cli", "sdk", "upper", "out"):
        p.add_argument("--" + name, type=Path)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--confirm-cost", action="store_true")
    p.add_argument("--max-requests", type=int)
    a = p.parse_args(argv)
    material()
    if not (a.live or a.smoke):
        print(
            canonical(
                {
                    "planned": {"dev": 16, "rewrite": 1, "holdout": 20},
                    "external_requests": 0,
                    "max_requests": CAP,
                    "max_answer_tokens": [4096, 256],
                    "max_rewrite_tokens": [16000, 1200],
                    "estimated_peak_cny": round(
                        estimate(36, 4096, 256) + estimate(1, 16000, 1200), 6
                    ),
                    "max_seconds": 900,
                    "policy": RULE,
                }
            )
        )
        return
    if not all((a.cli, a.sdk, a.upper, a.out)) or (
        a.live and (not a.confirm_cost or a.max_requests != CAP)
    ):
        p.error(
            "Require --cli, --sdk, --upper, --out and for live --confirm-cost --max-requests 37"
        )
    a.cli = a.cli.resolve(strict=True)
    a.sdk = a.sdk.resolve(strict=True)
    if not a.live:
        run(a, None)
        return
    from dotenv import dotenv_values

    values = dotenv_values(ROOT / ".env", interpolate=False)
    key = next(
        (
            values[k].strip()
            for k in (
                "LOOPFORGE_TEST_MODEL_API_KEY",
                "LOOPFORGE_GEPA_MODEL_API_KEY",
                "DEEPSEEK_API_KEY",
            )
            if values.get(k)
            and values[k].strip().startswith("sk-")
            and not values[k].strip().startswith("sk-your-")
        ),
        None,
    )
    if not key:
        p.error("No project DeepSeek key")
    with httpx.Client(
        headers={"Authorization": "Bearer " + key},
        timeout=httpx.Timeout(38, connect=12),
        follow_redirects=False,
    ) as client:
        run(a, client)


if __name__ == "__main__":
    main()
