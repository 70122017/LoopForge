"""Explicit, budgeted DeepSeek dispatch for the website. Only the parent holds the key."""

import os
import secrets
import subprocess
from dataclasses import asdict, replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Literal

import httpx
from pydantic import Field

from apps.api.app import access
from apps.api.app import models as m
from apps.api.app.core.config import settings
from packages.evaluation import archives as ar
from packages.evaluation import jobs
from packages.evaluation.comparison import fingerprint, usage_totals
from packages.evaluation.dimensions import Evidence, agent_evidence
from packages.evaluation.skill_bundle import Strict, encode
from scripts import pi_eval, pi_gateway, pi_sandbox, skill_eval
from scripts import skill_gateway as gw
from scripts import skill_runtime as rt
from scripts.skill_sandbox import staged_rows

NV = ar.ROOT / "benchmark_runs/nvcheck"
PYTHON = NV / "nv/bin/python"
SEND = "题面、输入、Skill、OpenCode 系统指令和工具记录。参考答案、评分器与密钥不进入模型消息。"


class Budget(Strict):
    requests: int = Field(gt=0, le=2_147_483_647)
    micro_cny: int = Field(gt=0, le=2_147_483_647)


class Online(jobs.Submission):
    mode: Literal["deepseek"]
    budget: Budget


def credentials():
    key = os.getenv("DEEPSEEK_API_KEY") or (
        settings.gepa_model_api_key
        if settings.gepa_model_api_base.rstrip("/")
        in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
        else ""
    )
    return key, os.getenv("LOOPFORGE_EVAL_LIVE_TOKEN", "")


def configured():
    key, token = credentials()
    return bool(key and token and key != token and PYTHON.is_file())


def ready():
    return configured() and (NV / "bin/opencode").is_file()


def available(agent):
    if agent == "opencode":
        return ready()
    if agent != "pi" or not configured():
        return False
    try:
        return (pi_sandbox.package_dir() / "dist/bundle/cli.js").is_file()
    except (RuntimeError, OSError):
        return False


def describe(spec, ctx, plan):
    if spec.budget.requests < ctx["planned"]:
        raise ValueError("insufficient_requests")
    files = [
        Path(__file__),
        ar.ROOT / "scripts/evaluation_sandbox.py",
        Path(gw.__file__),
        Path(rt.__file__),
    ]
    if spec.agent == "pi":
        files.append(Path(pi_gateway.__file__))
    ctx.update(
        mode="deepseek",
        limits=spec.budget.model_dump(),
        model=gw.MODEL,
        disclosure=SEND.replace("OpenCode", "Pi") if spec.agent == "pi" else SEND,
        price_micro=asdict(gw.PRICE),
        max_tokens=gw.MAX_OUT,
        runtime_sha=fingerprint([ctx["runtime_sha"], *[ar.digest(p.read_bytes()) for p in files]]),
        plan_sha=fingerprint(asdict(plan)),
    )
    ctx["permissions"]["network"] = "gateway → api.deepseek.com"
    return ctx


def usage(db, plan_id):
    rows = db.query(m.EvaluationCharge).filter_by(plan_id=plan_id).all()
    return {
        "requests": len(rows),
        "pending": sum(r.settled is None for r in rows),
        "micro_cny": sum(r.settled["cost"] if r.settled else r.reserved for r in rows),
        "input": sum(r.settled["input"] for r in rows if r.settled),
        "output": sum(r.settled["output"] for r in rows if r.settled),
    }


class Ledger(gw.Ledger):
    """Reserve against one total across the text and all file branches."""

    def __init__(self, path, job, branch, factory):
        self.factory, self.job, self.branch = factory, job, branch
        with factory() as db:
            used = usage(db, job.id)
        cap = job.snapshot["context"]["limits"]
        super().__init__(
            path,
            gw.Limits(cap["requests"] - used["requests"], cap["micro_cny"] - used["micro_cny"]),
        )
        self.blocked = False

    def record(self, event):
        if "failure" in event:
            self.blocked = True
        else:
            with self.factory() as db:
                identity = (self.job.id, self.branch, event["n"])
                if "reserved" in event:
                    from apps.worker.evaluations import owned

                    if not owned(db, self.job.lease_token) or not access.requester_allowed(
                        db, self.job
                    ):
                        raise ValueError("lost owner")
                    db.add(
                        m.EvaluationCharge(
                            plan_id=identity[0],
                            branch=identity[1],
                            number=identity[2],
                            reserved=event["reserved"],
                        )
                    )
                else:
                    db.get(m.EvaluationCharge, identity).settled = event
                db.commit()
        super().record(event)

    def invoke(self, answer, label, job, payload):
        if self.blocked or gw.PATHS.search(encode(payload)):
            raise ar.InvalidArchive("provider_stopped")
        try:
            return super().invoke(answer, label, job, payload)
        except Exception as exc:  # noqa: BLE001 - redact transport details
            self.blocked = True
            reason = "budget_exhausted" if str(exc) == "budget exceeded" else "provider_failed"
            raise ar.InvalidArchive(reason) from None


def send(payload):
    key, _ = credentials()
    if not configured() or payload["model"] != gw.MODEL:
        raise ValueError("provider disabled")
    with httpx.Client(timeout=90, trust_env=False, follow_redirects=False) as client:
        response = client.post(
            gw.ENDPOINT, headers={"Authorization": "Bearer " + key}, json=payload
        )
        response.raise_for_status()
        return response.json()


def agent(bundle, root, baseline, ledger, framework):
    cfg, name = bundle.config, bundle.name
    label = cfg.business + "-B"
    is_pi = framework == "pi"
    ids = {
        f"{name}-{framework}-{a}-{uid}-attempt{i:03}": (uid, a == "with")
        for a in (("without", "with") if baseline else ("with",))
        for uid in bundle.items
        for i in range(1, cfg.repeats + 1)
    }
    cases = {
        cfg.business: {
            "name": name,
            "cases": [(i.id, i.should_trigger) for i in bundle.items.values()],
        }
    }
    rt.stage(root / label, name, bundle.skill, staged_rows(bundle), snapshot=True)
    handler = pi_gateway.Handler if is_pi else gw.Handler
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        if is_pi:
            tasks = skill_eval.load(root / label / name / "evals/evals.json")["evals"]
            server.prompts = {row["id"]: row["prompt"] for row in tasks}
            server.inputs = {uid: bundle.tasks[uid].input_json for uid in bundle.items}
            server.jobs, server.skill, server.document = ids, name, bundle.skill
        server.token, server.root, server.label = secrets.token_hex(24), root, label
        server.job_pattern = gw.job_pattern(ids)
        server.answer, server.ledger = send, ledger
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            launch = {
                "agent": framework,
                "root": str(root),
                "label": label,
                "name": name,
                "count": len(bundle.items),
                "token": server.token,
                "port": server.server_port,
                "repeats": cfg.repeats,
                "baseline": baseline,
            }
            subprocess.run(
                [str(PYTHON), "-B", "-m", "scripts.evaluation_sandbox"],
                cwd=ar.ROOT,
                input=encode(launch).encode(),
                env={
                    "HOME": str(root),
                    "PYTHONNOUSERSITE": "1",
                    "LANG": "en_US.UTF-8",
                    "PATH": str(NV / "bin") + os.pathsep + os.environ.get("PATH", os.defpath),
                },
                check=True,
                timeout=1800,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            server.shutdown()
    ar.require(not ledger.blocked and not ledger.pending, "gateway_incomplete")
    if is_pi:
        usage, failures = rt.ledger(root / "ledger.jsonl", ledger.limits)
        ar.require(not failures, "gateway_incomplete")
        data, replies = pi_eval.collect(bundle, root / label, usage, live=True, baseline=baseline)
    else:
        data = rt.collect(
            root,
            True,
            arms="AB" if baseline else "B",
            cases=cases,
            repeats=cfg.repeats,
            limits=ledger.limits,
        )
    official = data["official"][label]
    ar.require(
        not data["failures"]
        and official["execution_status"] == "succeeded"
        and official["expected_attempts"] == official["scored_attempts"] == len(ids),
        "agent_incomplete",
    )
    return data, replies if is_pi else rt.capture(root, data, cases=cases, include_actions=True)


def execute(job, root, bundle, plan, notify, factory):
    from apps.api.app import evaluation_versions as versions

    ctx = job.snapshot["context"]
    spec = Online.model_validate(job.snapshot["spec"])
    paired = versions.SECOND in spec.files
    name = ctx["business"]
    ar.require(available(spec.agent), "provider_disabled")
    with factory() as db:
        ar.require(usage(db, job.id)["requests"] == 0, "dispatch_already_started")
    entry = ar.Entry(
        run_id=str(job.run_id),
        source="deepseek",
        stages=("P0", "P1"),
        businesses=(name,),
        variants=plan.ids,
        repeats=plan.repeats,
        planned=ctx["planned"],
        seal=fingerprint([ctx, job.evidence_sha]),
    )
    cases = {
        c.case: {
            **asdict(c),
            "prompt": bundle.items[c.case].prompt,
            "input": bundle.items[c.case].input,
        }
        for c in plan.cases
    }
    trials = {}
    if not paired:
        notify("direct")
        ledger = Ledger(root / "text.jsonl", job, "direct", factory)
        for key, contract in plan.expected():
            if key.candidate not in ("A", "B"):
                continue
            payload = bundle.tasks[key.case].payload(key.candidate, gw.MODEL, gw.MAX_OUT)
            raw, event = ledger.invoke(send, key.candidate, key.case, payload)
            msg = raw["choices"][0]["message"]
            ar.require(
                not msg.get("tool_calls") and isinstance(msg.get("content"), str), "invalid_text"
            )
            answer = msg["content"]
            grade = bundle.score(
                key, contract, answer, source="text", trace=fingerprint([payload, answer, event])
            )
            ev = Evidence(
                answer,
                usage={
                    "calls": 1,
                    "input": event["input"],
                    "output": event["output"],
                    "micro_cny": event["cost"],
                    "seconds": event["elapsed_ms"] / 1000,
                },
                call_numbers=[event["n"]],
            )
            trials[key] = ar.detail(
                entry,
                cases[key.case],
                key,
                {"grade": asdict(grade), **asdict(ev)},
                key.candidate,
                {},
            )
    for branch in plan.ids if paired else ["agent"]:
        notify("sandbox_" + branch if paired else "sandbox")
        active = bundle
        if branch == "V2":
            active, _ = jobs.prepare(
                versions.version(spec.model_copy(update={"mode": "simulation"}), branch),
                root / "pack" / "second-pack",
            )
        with TemporaryDirectory(dir="/private/tmp", prefix="lf-site-") as tmp:
            work = Path(tmp)
            ledger = Ledger(work / "ledger.jsonl", job, branch, factory)
            data, replies = agent(active, work, not paired, ledger, spec.agent)
        sub = pi_eval.plan_for(active) if spec.agent == "pi" else active.plan("live")
        sub = replace(sub, context={**sub.context, "mode": "live"})
        traces = ar.records(
            {
                work / "agent.json": encode(data).encode(),
                work / "replies.json": encode(replies).encode(),
            },
            work,
        )
        used = []
        for grade in skill_eval.agent_rows(active, sub, data, replies, {}):
            k = grade.key
            r, info = traces[k]
            ev = agent_evidence(r, info, available=k.candidate == "D")
            ev.usage = {f: r[f] for f in ("calls", "input", "output", "micro_cny", "seconds")}
            ev.call_numbers = [
                x["n"]
                for x in data["usage"]
                if x["job"]
                == f"{active.name}-{spec.agent}-{'with' if k.candidate == 'D' else 'without'}-{k.case}-attempt{k.repeat:03}"
            ]
            used.extend(ev.call_numbers)
            ar.require(
                len(ev.call_numbers) == r["calls"] and r["seconds"] is not None, "usage_mismatch"
            )
            variant = branch if paired else k.candidate
            item = ar.detail(
                entry, cases[k.case], k, {"grade": asdict(grade), **asdict(ev)}, variant, traces
            )
            if paired:
                item = versions.version_trial(item, job.run_id, branch, branch)
            trials[item.key] = item
        ar.require(not traces and sorted(used) == list(range(1, ledger.count + 1)), "missing_calls")
    notify("scoring")
    ar.require(set(trials) == set(dict(plan.expected())), "incomplete_run")
    groups = {
        a: ar.dimensions([t for k, t in trials.items() if k.candidate == a], plan.repeats)
        for a in plan.ids
    }
    total = usage_totals([t.grade() for t in trials.values()])
    with factory() as db:
        verify_usage(db, job, total)
    return ar.Report(
        **entry.model_dump(),
        complete=True,
        valid=len(trials),
        cases=len(bundle.items),
        model=gw.MODEL,
        limits=ctx["limits"],
        plan_sha={"preview": ctx["plan_sha"]},
        skill_sha={
            a: ctx["manifest"][f] for a, f in versions.SKILLS.items() if f in ctx["manifest"]
        },
        totals=total,
        offline={},
        overall=groups,
        by_business={name: groups},
        by_skill={},
        by_scope={},
        assessments={k: {"status": "not_assessed"} for k in ("model", "human")},
        arm_labels={"V1": "original", "V2": "candidate"} if paired else ar.ARMS,
        framework=ctx["framework"],
        permissions=ctx["permissions"],
        price_micro=ctx["price_micro"],
    ), trials


def verify_usage(db, job, total):
    billed = usage(db, job.id)
    ar.require(
        not billed["pending"]
        and total["calls"] == billed["requests"]
        and all(total[k] == billed[k] for k in ("input", "output", "micro_cny")),
        "usage_mismatch",
    )
