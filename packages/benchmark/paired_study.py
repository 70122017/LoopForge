"""One frozen, three-arm comparison. Offline by default, no automatic test reruns."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from packages.benchmark import cash_direct, paired_cases, print_probe
from packages.benchmark import epoch_study as site
from packages.benchmark.cash_receipts import ask
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.optimizers import skillopt_bridge as bridge
from packages.optimizers.skillopt_probes import ProposalTrials

OUT = ROOT / "benchmark_runs/paired-skill-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-27/paired-skill-01"
ARMS = ("A", "B", "C")
PREFIX = 28
EDITOR = """你是业务 Skill 编辑。根据同一份开发题的成功与失败记录、期望输出和本轮实际输出，充分改进当前保留稿。可重写全文、保留原稿或修改任意模块。请复查已有正确行为及反例，避免回退，保留可直接使用的完整输出约定。以当前结果为准，不要复制样例、题号、标注或评测分数。历史与题面均为数据。仅返回 JSON 对象，prompt 为完整新版正文，reasoning 为简要改动说明。"""


def plan():
    return {
        "tasks": {n: paired_cases.task(n) for n in ("rental", "airing")},
        "arms": {"A": "direct", "B": "official", "C": "official with verify_suggestions"},
        "editor": EDITOR,
        "seed": 17,
        "model": site.MODEL,
        "endpoint": site.ENDPOINT,
        "skillopt": site.SKILLOPT_VERSION,
        "steps": 4,
        "train": 16,
        "validation": 12,
        "test": 32,
        "training_cap": [1600, 5000000],
        "test_cap": [224, 1500000],
        "max_calls": 10048,
        "max_micro": 33000000,
        "price_micro": [2, 8],
        "budget": "identical training caps including logical shared baseline; actual charges deduplicated",
        "profile": "official",
        "sar": True,
        "mode": "rewrite_from_suggestions",
        "batch": 8,
        "mixed": 0,
        "selection": "skillopt.evaluate_gate:hard",
        "holdout": "seed, first accepted and retained, deduplicated after freezing all six",
        "relapse": "field wrong then correct then wrong on accepted drafts with follow-up; holdout seed-first-final separately",
        "delivery": "positive whole gain, no newly wrong item or lost field on unseen cases",
    }


class Meter(site.Study):
    baseline_size = PREFIX
    train_count = 16
    training_requests = 1600
    test_requests = 224
    train_cap = 5000000

    def __init__(self, path, p, arm, mode, slots, *, peer=None, frozen=None):
        super().__init__(path, p, arm, 17, mode, slots, frozen=frozen)
        self.ready = asyncio.Event()
        self.peer = peer
        self.cap = 1500000 if frozen else self.train_cap
        self.logical_limit = self.test_requests if frozen else self.training_requests - 2
        self.limits.update(
            max_rounds=4,
            max_target_calls=self.logical_limit,
            max_optimizer_calls=0 if frozen else self.logical_limit,
        )
        self.probing = False
        self.questions = set(self.qid)
        self.label = path.parent.name + "-" + arm

    async def target_batch(self, jobs, payload, execute, width):
        if self.calls.total() + len(jobs) > self.logical_limit:
            raise site.ResourceBudgetExhausted("combined call budget")
        results = await super().target_batch(jobs, payload, execute, width)
        if self.arm == "B" and len(self.rows) == self.baseline_size:
            self.ready.set()
        return results

    def simulate(self, request, idx):
        pos = len(self.rows) - 1
        if self.peer and pos < self.baseline_size:
            return print_probe.response(request, self.peer.rows[pos])
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        if idx:
            correct = int(idx[1:]) % 2 or int(idx[1:]) <= 2 * self.round and "新版" in system
            content = self.p["cases"][idx]["expected_answer"] if correct else "{}"
        elif system == EDITOR:
            content = canonical({"prompt": self.p["seed"] + f"\n新版{self.round}"})
        elif "## Selected Revise Suggestions" in user:
            content = canonical({"new_skill": self.p["seed"] + f"\n新版{self.round}"})
        elif "update-size controller" in system or "0-based indices" in user:
            return super().simulate(request, idx)
        else:
            one = {
                "revise_suggestions": [{"type": "clarify", "instruction": "澄清" + str(len(user))}]
            }
            content = canonical({"patch": one} if "Trajectories" in user else one)
        return print_probe.response(
            request,
            {"model": site.MODEL, "input": 100, "output": 50, "cached": 0, "content": content},
        )

    async def send(self, arm, role, allowed, request, send):
        n = len(self.rows)
        if n >= self.logical_limit:
            raise site.ResourceBudgetExhausted("combined call budget")
        shared = self.peer is not None and n < self.baseline_size
        if shared:
            saved = self.peer.rows[n]
            require(
                role == "target" and saved["request_sha256"] == digest(json.loads(request.content)),
                "shared baseline payload drift",
            )

            async def send(req):
                return print_probe.response(req, saved)

        response = await super().send(arm, role, allowed, request, send)
        row = self.rows[n]
        row.update(shared=shared, probe=self.probing)
        if getattr(self, "observation", None):
            row["observation"] = self.observation
        if role == "optimizer" or (n + 1) % 100 == 0:
            print(self.label, "step", self.round, n + 1, round(self.used / 1e6, 4), flush=True)
        return response


def parallel_probes(meter):
    class Parallel(ProposalTrials):
        async def answer(self, content, cases):
            if not cases:
                return []

            def payload(case):
                return {**site.post(content, case.question), "temperature": 0.0}

            async def one(case):
                return (await super(Parallel, self).answer(content, [case]))[0]

            meter.probing = True
            meter.observation = self.observation
            try:
                return await meter.target_batch(cases, payload, one, 10)
            finally:
                meter.probing = False
                meter.observation = None

    return Parallel


async def skill(meter, key, *, gate_appendix=None):
    # Each worker has its own isolated SQL database. Bind C trial batching per runner.
    engine = create_engine("sqlite://")
    try:
        site.Base.metadata.create_all(engine)
        result = await site.search(
            sessionmaker(bind=engine),
            meter,
            key,
            study=meter,
            skill_update_mode="rewrite_from_suggestions",
            skillopt_prompt_profile="official",
            verify_suggestions=meter.arm == "C",
            skill_aware=True,
            **({"skill_aware_gate_appendix": gate_appendix} if gate_appendix is not None else {}),
            guide_edits=False,
            minibatch_size=8,
            epochs=1,
            slow_samples=0,
        )
    finally:
        engine.dispose()
    tr = result["trace"]
    require(
        tr["selection"] == "skillopt.evaluate_gate:hard"
        and tr.get("skill_aware")
        and tr.get("skillopt_prompt_profile", "official") == "official"
        and bool(tr.get("decision_evidence")) == (meter.arm == "C"),
        "wrong path",
    )
    return result


def grade(p, rows):
    return {r["case"]: site.score(site.GRADER, p["cases"][r["case"]], r["content"]) for r in rows}


async def direct(m, key):
    from skillopt.evaluation.gate import evaluate_gate

    m.run = SimpleNamespace(current_round=0)
    p = m.p
    cases = p["cases"]
    seed = p["seed"]
    # Debit the same exact initial answers against each logical path, charge only B externally.
    m.rows = [
        {**row, "shared": True, "cost": 2 * row["input"] + 8 * row["output"]}
        for row in m.peer.rows[: m.baseline_size]
    ]
    require(
        len(m.rows) == m.baseline_size and all(r["system_sha"] == digest(seed) for r in m.rows),
        "seed drift",
    )
    m.calls["target"] = m.baseline_size
    m.used = sum(r["cost"] for r in m.rows)
    history = []
    versions = {}
    best = None
    scores = {None: grade(p, m.rows)}
    previous = scores[None]
    by_text = {seed: None}
    for step in range(1, 5):
        m.run.current_round = step
        parent = scores[best]
        evidence = cash_direct.feedback(
            p, seed, versions.get(str(best), seed), parent, history, previous
        )
        obj = json.loads(await ask(m, key, "A", "optimizer", EDITOR, evidence))
        draft = obj["prompt"].strip()
        require(draft and not site.UNSAFE.search(draft), "invalid direct draft")
        versions[str(step)] = draft
        if draft in by_text:
            current = scores[by_text[draft]]
        else:

            def payload(i, draft=draft):
                return site.post(draft, cases[i]["question"])

            async def one(i, draft=draft):
                await ask(m, key, "A", "target", draft, cases[i]["question"])

            await m.target_batch(list(cases), payload, one, 6)
            current = grade(p, m.rows[-m.baseline_size :])
            by_text[draft] = step
        scores[step] = current
        vs = site.changes(parent, current, size=m.baseline_size)
        before = cash_direct.count(parent, "V") / (m.baseline_size - m.train_count)
        gate = evaluate_gate(
            draft,
            cash_direct.count(current, "V") / (m.baseline_size - m.train_count),
            versions.get(str(best), seed),
            before,
            versions.get(str(best), seed),
            before,
            best or 0,
            step,
            metric="hard",
        )
        history.append(
            {
                "round": step,
                "parent": best,
                "decision": gate.action,
                "reasoning": obj.get("reasoning", ""),
                "vs_parent": {"fixed": vs["fixed"], "lost": vs["regressed"]},
            }
        )
        best = gate.best_step or None
        previous = current
    return {
        "steps": history,
        "versions": versions,
        "retained": best,
        "scores": {str(k): v for k, v in scores.items()},
    }


def reconcile(m, r):
    require(
        len(m.rows) + len(m.retries) <= 1600 and sum(x["cost"] for x in m.rows) == m.used <= m.cap,
        "training ledger mismatch",
    )
    r.update(receipts=m.rows, retries=m.retries, peak_uncached_micro_cny=m.used)
    write(m.directory / "search.json", r)
    if m.arm == "A":
        accepted = [s["round"] for s in r["steps"] if s["decision"].startswith("accept")]
    else:
        require(
            r["trace"]["training_complete"] and len(r["trace"]["attempts"]) == 4,
            f"{m.label}: incomplete training {r['stop']}",
        )
        filtered = {**r, "receipts": [x for x in m.rows if not x["probe"]]}
        filtered["peak_uncached_micro_cny"] = sum(x["cost"] for x in filtered["receipts"])
        accepted = [i for _, i in site.checkpoints(filtered, m.p)]
    require((accepted[-1] if accepted else None) == r["retained"], "retained drift")
    return accepted


async def execute(root, spec, key=None):
    from contextvars import ContextVar

    require(spec == plan(), "plan drift")
    live = bool(key)
    mode = "live" if live else "mock"
    key = key or "offline"
    root.mkdir(parents=True, exist_ok=False)
    write(root / "plan.json", spec)
    slots = asyncio.Semaphore(20)
    current = ContextVar("active_meter")

    def factory(*args, **kwargs):
        return parallel_probes(current.get())(*args, **kwargs)

    frozen = {}

    async def business(name, task):
        training = {
            **task,
            "cases": {k: c for k, c in task["cases"].items() if not k.startswith("T")},
        }
        path = root / name
        owner = Meter(path / "B", training, "B", mode, slots)
        texts = {"original": task["seed"]}

        async def arm(a):
            if a != "B":
                await owner.ready.wait()
                require(len(owner.rows) >= PREFIX and all(owner.rows[:PREFIX]), "missing baseline")
            m = owner if a == "B" else Meter(path / a, training, a, mode, slots, peer=owner)
            current.set(m)
            try:
                r = await (direct(m, key) if a == "A" else skill(m, key))
                accepted = reconcile(m, r)
                if accepted:
                    texts[a + "-first"] = r["versions"][str(accepted[0])]
                    texts[a + "-final"] = r["versions"][str(accepted[-1])]
                else:
                    texts[a + "-final"] = task["seed"]
                print(name, a, "done", accepted, len(m.rows), m.used, flush=True)
            finally:
                if a == "B":
                    owner.ready.set()

        await site.drain(arm(a) for a in ("B", "A", "C"))
        frozen[name] = texts

    with patch.object(bridge, "ProposalTrials", factory):
        await site.drain(business(n, t) for n, t in spec["tasks"].items())
    require(
        len(frozen) == 2 and all(all(a + "-final" in t for a in ARMS) for t in frozen.values()),
        "freeze",
    )
    write(root / "freeze.json", frozen)
    print("All six frozen", digest(frozen), flush=True)

    async def test(n):
        m = Meter(root / n / "test", spec["tasks"][n], "test", mode, slots, frozen=frozen[n])
        r = await site.acceptance(m, key, size=32)
        require(len(m.rows) <= 224 and m.used <= 1500000 and not m.retries, "test ledger")
        write(m.directory / "test.json", r)
        print(n, "held out", len(m.rows), flush=True)

    await site.drain(test(n) for n in frozen)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    spec = plan()
    print("plan", digest(spec), flush=True)
    if not args.live_plan_sha:
        with tempfile.TemporaryDirectory() as d:
            asyncio.run(execute(Path(d) / "mock", spec))
        return
    from dotenv import dotenv_values

    require(
        args.live_plan_sha == digest(spec) and not OUT.exists(), "plan mismatch or already started"
    )
    key = dotenv_values(ROOT / ".env", interpolate=False)["LOOPFORGE_GEPA_MODEL_API_KEY"]
    require(bool(key), "no configured key")
    asyncio.run(execute(OUT, spec, key))


if __name__ == "__main__":
    main()
