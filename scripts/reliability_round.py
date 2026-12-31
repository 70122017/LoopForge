"""P2 matched OpenCode trial. Planning and scripted rehearsal never open model credentials."""

import argparse
import secrets
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from http.server import ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path
from threading import Lock, Thread

from packages.evaluation.comparison import fingerprint
from packages.evaluation.reliability import MODES, instruction
from packages.evaluation.skill_bundle import Bundle, encode
from scripts import skill_gateway as gw
from scripts import skill_runtime as rt
from scripts.delivery_policy import DeliveryPolicy, ReviewLedger
from scripts.probe_nvidia_local import local_env
from scripts.skill_dimensions import check, hashed
from scripts.skill_eval import load, save
from scripts.skill_sandbox import scripted_step, staged_rows

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "examples/benchmark/reliability-02"
PACKS = ROOT / "examples/skill-packs"
BASE = ROOT / "docs/checkpoints/2026-12-28"
OUT = BASE / "skill-reliability-02"
NAMES = ("rental", "airing", "fund-election")
OPTIONS = {6: gw.Limits(1440, 15_000_000), 4: gw.Limits(960, 10_000_000)}


def bundle_for(name, size):
    src = PACKS / name
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        shutil.copyfile(src / "SKILL.md", dest / "SKILL.md")
        (dest / "config.yaml").write_text(
            (src / "config.yaml").read_text().replace("repeats: 1", "repeats: 2")
        )
        raw = (DATA / f"{name}.jsonl").read_text().splitlines()
        (dest / "dataset.jsonl").write_text("\n".join(raw[:size]) + "\n")
        return Bundle(dest)


def policy_for(bundle, mode):
    rule = PACKS / bundle.config.business / "checks.yaml"
    return DeliveryPolicy.bind(mode, bundle.tasks, rule.read_text())


def spec(bundle):
    return {
        bundle.config.business: {
            "name": bundle.name,
            "cases": [(r.id, r.should_trigger) for r in bundle.items.values()],
        }
    }


def jobs(bundle):
    return {
        f"{bundle.name}-opencode-{arm}-{uid}-attempt{i:03}"
        for uid in bundle.items
        for arm in ("with", "without")
        for i in (1, 2)
    }


def stage(bundle, mode, folder):
    rt.stage(
        folder,
        bundle.name,
        bundle.skill,
        staged_rows(bundle),
        snapshot=True,
        guidance=instruction(mode),
    )
    return {str(p.relative_to(folder)): hashed(p) for p in sorted(folder.rglob("*")) if p.is_file()}


def plan(size):
    cases = {}
    runtime_files = [
        "scripts/" + n + ".py"
        for n in (
            "reliability_round",
            "skill_gateway",
            "delivery_policy",
            "skill_runtime",
            "nvidia_local_gateway",
            "probe_nvidia_local",
            "skill_sandbox",
            "skill_eval",
            "skill_dimensions",
        )
    ]
    runtime_files += [
        "packages/evaluation/" + n + ".py"
        for n in (
            "skill_bundle",
            "reliability",
            "dimensions",
            "agent_delivery",
            "comparison",
            "harness",
        )
    ]
    runtime_files += ["packages/experiments/transport.py", "packages/experiments/runner.py"]
    runtime_files += [
        "examples/benchmark/skill-execution/" + n + ".py" for n in ("reply", "grader", "snapshot")
    ]
    for name in NAMES:
        bundle = bundle_for(name, size)
        old = Bundle(PACKS / name)
        policy = policy_for(bundle, "checked")
        prior = load(BASE / "skill-reliability-01" / name / "integrity.json")["plan"]
        check(
            bundle.config.repeats == 2
            and bundle.config.model == gw.MODEL
            and bundle.config.business == name,
            "wrong configuration",
        )
        check(
            bundle.manifest["SKILL.md"] == prior["pack"]["SKILL.md"]
            and policy.checks_sha == prior["checks_sha"],
            "skill or rules changed",
        )
        check(
            len(jobs(bundle)) == 4 * size
            and sum(r.should_trigger for r in bundle.items.values()) == size // 2,
            "case allocation",
        )
        check(len({r.family for r in bundle.items.values()}) == size, "duplicate task family")
        check(
            not set(bundle.items) & set(old.items)
            and not {t.input_json for t in bundle.tasks.values()}
            & {t.input_json for t in old.tasks.values()},
            "old task",
        )
        for uid, r in bundle.items.items():
            check(
                policy.tools[uid].inspect(encode(r.expected))["status"] == "clear",
                "public contract mismatch",
            )
        with tempfile.TemporaryDirectory() as tmp:
            staged = {m: stage(bundle, m, Path(tmp) / m) for m in MODES}
        cases[name] = {
            "cases": [asdict(c) for c in bundle.plan("replay").cases],
            "manifest": bundle.manifest,
            "checks": policy.checks_sha,
            "staged": staged,
            "jobs": sorted(jobs(bundle)),
        }
    return {
        "size": size,
        "repeats": 2,
        "expected_trials": size * 36,
        "policies": {m: instruction(m) for m in MODES},
        "limits": asdict(OPTIONS[size]),
        "model": gw.MODEL,
        "endpoint": gw.ENDPOINT,
        "price": asdict(gw.PRICE),
        "max_tokens": gw.MAX_OUT,
        "temperature": 0,
        "thinking": "disabled",
        "permission": "read task input and result, write result, skill in D only",
        "skill_arms": ["C", "D"],
        "tasks": cases,
        "framework": {"skillevaluator": "1.5.0", "harbor": "0.27.0", "opencode": "1.19.5"},
        "runtime": {k: hashed(ROOT / k) for k in runtime_files},
    }


def freeze(out, size):
    protocol = plan(size)
    out.mkdir(parents=True)
    save(out / "plan.json", protocol)
    print(fingerprint(protocol), flush=True)


class Pool:
    """Single budget shared by all Harbor runs, including outstanding reservations."""

    def __init__(self, limits):
        self.limits = limits
        self.lock = Lock()
        self.meters = []

    def total(self):
        return sum(m.count for m in self.meters), sum(m.used for m in self.meters)


class Meter(ReviewLedger):
    def __init__(self, path, pool, policy):
        super().__init__(path, pool.limits, policy)
        self.pool = pool
        self.provider = []
        with pool.lock:
            pool.meters.append(self)

    def reserve(self, label, job, payload):
        with self.pool.lock:
            count, used = self.pool.total()
            others = self.pool.limits
            self.limits = gw.Limits(
                others.requests - count + self.count, others.micro_cny - used + self.used
            )
            return super().reserve(label, job, payload)

    def settle(self, event, usage, elapsed):
        with self.pool.lock:
            return super().settle(event, usage, elapsed)

    def invoke(self, answer, label, job, payload):
        def metered(request):
            nonlocal request_sha
            request_sha = fingerprint(request)
            return answer(request)

        request_sha = None
        result, event = super().invoke(metered, label, job, payload)
        usage = result["usage"]
        row = {
            "n": event["n"],
            "job": job,
            "payload_sha": request_sha,
            "id_sha": fingerprint(result.get("id")),
            "model": result.get("model"),
            "input": usage["prompt_tokens"],
            "output": usage["completion_tokens"],
            "cached": usage.get("prompt_cache_hit_tokens"),
            "finish": result["choices"][0].get("finish_reason"),
        }
        with self.lock:
            self.provider.append(row)
        return result, event


def mock(payload):
    path = next(t for t in payload["tools"] if t["function"]["name"] == "read")["function"][
        "parameters"
    ]["properties"]["filePath"]["enum"][0]
    steps = [("read", {"filePath": path}), ("write", {"filePath": "result.json", "content": "{}"})]
    if instruction("readback") in str(payload["messages"]):
        steps.append(("read", {"filePath": "result.json"}))
    return scripted_step(payload, steps, "{}")


def provider(client, key):
    def answer(payload):
        raw = encode(payload)
        if (
            payload["model"] != gw.MODEL
            or key in raw
            or gw.PATHS.search(raw)
            or str(ROOT) in raw
            or "expected_output" in raw
            or "should_trigger" in raw
            or '"expected":' in raw
            or "CASES =" in raw
        ):
            raise ValueError("local data")
        response = client.post(
            gw.ENDPOINT, json=payload, headers={"Authorization": "Bearer " + key}
        )
        response.raise_for_status()
        return response.json()

    return answer


def batch(out, protocol, pool, answer, name, mode, live):
    bundle = bundle_for(name, protocol["size"])
    policy = policy_for(bundle, mode)
    dest = out / name / mode
    dest.mkdir(parents=True)
    label = name + "-B"
    root = Path(tempfile.mkdtemp(prefix="lf-p2-", dir="/private/tmp"))
    work = root / label
    check(stage(bundle, mode, work) == protocol["tasks"][name]["staged"][mode], "staging drift")
    meter = Meter(root / "ledger.jsonl", pool, policy)
    with ThreadingHTTPServer(("127.0.0.1", 0), gw.Handler) as server:
        server.token = secrets.token_hex(24)
        server.root = root
        server.label = label
        server.job_pattern = gw.job_pattern(jobs(bundle))
        server.answer = answer
        server.ledger = meter
        env = local_env(root, server)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            rt.evaluate(work, env, bundle.name, label, root / "sandbox.log", 2, len(bundle.items))
        finally:
            server.shutdown()
            shutil.copyfile(root / "ledger.jsonl", dest / "ledger.jsonl")
            save(dest / "provider.json", sorted(meter.provider, key=lambda x: x["n"]))
            save(dest / "feedback.json", sorted(policy.feedback, key=lambda x: x["request"]))
    data = rt.collect(root, live, arms="AB", cases=spec(bundle), repeats=2, limits=pool.limits)
    save(dest / "agent.json", data)
    replies = rt.capture(root, data, cases=spec(bundle), include_actions=True)
    save(dest / "replies.json", replies)
    print(
        name,
        mode,
        "tasks",
        len(replies),
        "errors",
        sum(bool(r["error"]) for r in data["records"]),
        "calls",
        meter.count,
        "micro_cny",
        meter.used,
        flush=True,
    )
    if not live:
        check(
            not data["failures"]
            and len(replies) == 4 * protocol["size"]
            and not any(r["error"] for r in data["records"]),
            "offline probe failed",
        )
        check(
            len(policy.feedback) == (len(replies) if mode == "checked" else 0),
            "missing mock feedback",
        )
    shutil.rmtree(root / "node_modules")
    if not live:
        shutil.rmtree(root)


def execute(out, protocol, answer, live):
    pool = Pool(OPTIONS[protocol["size"]])
    # Rotate mode position across businesses. All modes have both Skill settings.
    with ThreadPoolExecutor(max_workers=3) as executor:
        tasks = [
            executor.submit(batch, out, protocol, pool, answer, name, MODES[(i + j) % 3], live)
            for j in range(3)
            for i, name in enumerate(NAMES)
        ]
        for t in tasks:
            t.result()
    check(not any(m.pending for m in pool.meters), "unsettled calls")
    save(
        out / "finished.json",
        {
            "plan_sha": fingerprint(protocol),
            "live": live,
            "calls": pool.total()[0],
            "micro_cny": pool.total()[1],
        },
    )


def launch(out, approval, live):
    protocol = load(out / "plan.json")
    check(fingerprint(protocol) == approval and plan(protocol["size"]) == protocol, "changed plan")
    check(
        version("skillevaluator") == "1.5.0" and version("harbor") == "0.27.0",
        "wrong sandbox versions",
    )
    check(
        shutil.which("opencode") is not None and shutil.which("rg") is not None, "missing runtime"
    )
    check(
        hashed(Path(shutil.which("opencode")))
        == hashed(ROOT / "benchmark_runs/nvcheck/bin/opencode"),
        "unexpected binary",
    )
    if live:
        import httpx
        from dotenv import dotenv_values

        check(out.resolve() == OUT and not (out / "started.json").exists(), "single live round")
        key = dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
        check(key, "missing project key")
        with (out / "started.json").open("x") as f:
            f.write(encode({"plan_sha": approval, "limits": protocol["limits"]}))
        with httpx.Client(trust_env=False, timeout=65, follow_redirects=False) as client:
            execute(out, protocol, provider(client, key), True)
    else:
        check(out.resolve() != OUT, "keep mock data separate")
        execute(out, protocol, mock, False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan", type=int, choices=OPTIONS)
    group.add_argument("--rehearse")
    group.add_argument("--live")
    args = parser.parse_args()
    if args.plan:
        freeze(args.out, args.plan)
    else:
        launch(args.out, args.live or args.rehearse, bool(args.live))
