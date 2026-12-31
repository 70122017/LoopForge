"""Scripted transport only. SkillEvaluator, Harbor and OpenCode perform the actual file I/O."""

import runpy
import secrets
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from packages.evaluation.skill_bundle import Strict, encode, lines
from scripts import skill_gateway as gateway
from scripts import skill_runtime as runtime
from scripts.probe_nvidia_local import local_env


class Fixture(Strict):
    case: str
    load_skill: bool
    answer: str


def staged_rows(bundle):
    for row in bundle.items.values():
        raw = bundle.tasks[row.id].input_json.encode()
        if len(raw) > 16384:
            raise ValueError("input exceeds the file verifier limit")
        yield row.id, row.should_trigger, row.prompt, raw, row.expected


def scripted(payload, fixtures):
    """No access to gold answers, labels, grading code or local paths."""
    tools = {
        t["function"]["name"]: t["function"]["parameters"]["properties"] for t in payload["tools"]
    }
    path = tools["read"]["filePath"]["enum"][0]
    entry = fixtures[path.split("/")[1]]
    steps = [("read", {"filePath": path})]
    if entry.load_skill and "skill" in tools:
        steps.append(("skill", {"name": tools["skill"]["name"]["enum"][0]}))
    steps.extend(
        [
            ("write", {"filePath": "result.json", "content": entry.answer}),
            ("read", {"filePath": "result.json"}),
        ]
    )
    return scripted_step(payload, steps, entry.answer)


def scripted_step(payload, steps, final):
    i = sum(len(m.get("tool_calls", [])) for m in payload["messages"])
    if i < len(steps):
        name, args = steps[i]
        message = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": encode(args)},
                }
            ]
        }
    else:
        message = {"content": final}
    return {
        "choices": [{"message": message}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


class WorkspaceLedger(gateway.Ledger):
    """Inventory each fresh Harbor workspace before the scripted client can issue a tool."""

    def __init__(self, path, limits, bundle):
        super().__init__(path, limits)
        self.initial = {}
        self.skill = (bundle.name, runtime.sha(bundle.skill.encode()))
        self.cases = {
            uid: (runtime.sha(task.input_json.encode()), None) for uid, task in bundle.tasks.items()
        }
        self.inspect = runpy.run_path(str(runtime.VERIFIER / "workspace_snapshot.py"))[
            "workspace_snapshot"
        ]

    def invoke(self, answer, label, job, payload):
        with self.lock:
            if job not in self.initial:
                targets = gateway.targets(job)
                uid = targets["read"][0].split("/")[1]
                entry = {"id": uid, "has_skill": "skill" in targets}
                base = self.path.parent / label / "output" / self.skill[0]
                pattern = f"*/_harbor-jobs/{job}/{uid}__*/local-environment/workspace"
                (workspace,) = {p.resolve() for p in base.glob(pattern)}
                if not workspace.is_relative_to(base.resolve()):
                    raise ValueError("invalid sandbox workspace")
                self.initial[job] = self.inspect(workspace, self.cases, self.skill, entry)
        return super().invoke(answer, label, job, payload)


def load_fixtures(bundle, path):
    """Use the sandbox's own file and coverage checks during the workbench preview."""
    fixtures = {}
    for obj in lines(path):
        f = Fixture.model_validate(obj)
        if f.case in fixtures or len(f.answer.encode()) > 4096 or not f.answer.strip():
            raise ValueError("invalid fixture")
        fixtures[f.case] = f
    if fixtures.keys() != bundle.items.keys():
        raise ValueError("fixture coverage differs from plan")
    return fixtures


def simulate_local(bundle, path, out, *, policy=None, probe=None, workspace_audit=False):
    cfg = bundle.config
    if cfg.model != gateway.MODEL:
        raise ValueError("this offline gateway emulates deepseek-flash only")
    if version("skillevaluator") != "1.5.0" or version("harbor") != "0.27.0":
        raise ValueError("unexpected sandbox version")
    fixtures = load_fixtures(bundle, path)
    name = bundle.name
    label = cfg.business + "-B"
    jobs = {
        f"{name}-opencode-{arm}-{uid}-attempt{i:03}"
        for arm in ("without", "with")
        for uid in fixtures
        for i in range(1, cfg.repeats + 1)
    }
    cases = {
        cfg.business: {
            "name": name,
            "cases": [(r.id, r.should_trigger) for r in bundle.items.values()],
        }
    }
    with TemporaryDirectory(dir="/private/tmp", prefix="lf-skill-pack-") as tmp:
        root = Path(tmp)
        work = root / label
        runtime.stage(
            work,
            name,
            bundle.skill,
            staged_rows(bundle),
            snapshot=True,
            guidance=policy.guidance if policy else "",
            workspace_audit=workspace_audit,
        )
        with ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler) as server:
            server.token = secrets.token_hex(24)
            server.root = root
            server.label = label
            server.job_pattern = gateway.job_pattern(jobs)
            server.answer = lambda data: (probe or scripted)(data, fixtures)
            # A scripted job has read, optional skill, write, readback and final reply.
            # An audit probe may also read an absent result before writing its draft.
            per_job = 8 if workspace_audit else 7 if probe else 5
            limits = gateway.Limits(per_job * len(jobs), gateway.CAP)
            if workspace_audit:
                if policy is not None:
                    raise ValueError("workspace audit uses unmodified scripted responses")
                server.ledger = WorkspaceLedger(root / "ledger.jsonl", limits, bundle)
            else:
                server.ledger = (policy.ledger if policy else gateway.Ledger)(
                    root / "ledger.jsonl", limits
                )
            env = local_env(root, server)
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                runtime.evaluate(
                    work, env, name, label, out / "sandbox.log", cfg.repeats, len(fixtures)
                )
            finally:
                server.shutdown()
        data = runtime.collect(
            root, False, arms="AB", cases=cases, repeats=cfg.repeats, limits=limits
        )
        info = data["official"][label]
        if (
            data["failures"]
            or info["execution_status"] != "succeeded"
            or info["expected_attempts"] != len(jobs)
            or info["scored_attempts"] != len(jobs)
        ):
            raise ValueError("incomplete simulated execution")
        replies = runtime.capture(
            root,
            data,
            cases=cases,
            include_actions=True,
            initial=server.ledger.initial if workspace_audit else None,
        )
        (out / "agent.json").write_text(encode(data))
        (out / "replies.json").write_text(encode(replies))
        return fixtures, data, replies
