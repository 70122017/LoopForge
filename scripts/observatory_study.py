"""Phase four. Offline by default. Reuse frozen engines and score only after all lanes finish."""

import argparse
import asyncio
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import asdict
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models as m
from apps.api.app.iteration_acceptance import accept, acceptance_budget, snapshots
from apps.api.app.iteration_offline import Lane, answer_model, request_body
from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_report import assess_runs
from packages.evaluation.skill_bundle import Bundle, encode, lines, parse
from packages.experiments.runner import Limits
from packages.experiments.transport import CallLedger
from packages.loop_core.llm_client import completion_error
from packages.optimizers import (
    GEPA_VERSION,
    SKILLOPT_VERSION,
    check_skillopt,
    load_gepa,
    skillopt_business,
)
from scripts import skill_gateway as gw
from scripts.iteration_offline import EXECUTION_SOURCES, FEEDBACK_PROTOCOL, ROUTES, bind, write

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples/observatory-study"
CHECKPOINT = ROOT / "docs/checkpoints/2026-12-29/observatory-study-01"
STUDY = ROOT / "benchmark_runs/observatory-study-01-resume"
LANE = Limits(320, 3_000_000)
TEXT = Limits(960, 3_000_000)
AGENT = Limits(760, 7_000_000)
SETTINGS = {
    "rounds": 4,
    "skillopt_profile": skillopt_business.PROFILE,
    "seed": 41,
    "target_limit": LANE.requests,
    "edit_limit": LANE.requests,
    "acceptance_limit": TEXT.requests,
    "acceptance_repeats": 2,
    "critical": ["开顶", "曝光帧"],
    "goal": "根据开发案例完善星台观测排程，准确处理条件、例外和整帧时间，保持四个字段及类型。",
}


def read(path):
    return parse(path.read_text())


def protocol():
    load_gepa()
    check_skillopt()
    bundle = Bundle(PACK)
    families = read(PACK / "families.json")
    rows = list(bundle.items.values())
    agent = list(lines(PACK / "agent.jsonl"))
    old = ROOT / "examples/iteration-observatory"
    seen = [x for p in (old, old / "agent") for x in lines(p / "dataset.jsonl")]
    values = [r.input["观测参数"] for r in rows] + [r["input"]["观测参数"] for r in agent]
    partitions = Counter(families[r.family] for r in rows)
    if (
        bundle.config.model != gw.MODEL
        or bundle.config.grader != "json"
        or bundle.config.repeats != 1
        or len(agent) != 8
        or len(set(values)) != 68
        or set(values) & {r["input"]["观测参数"] for r in seen}
        or set(families) & {r["family"] for r in agent}
        or (set(families) | {r["family"] for r in agent}) & {r["family"] for r in seen}
        or partitions != {"train": 16, "validation": 12, "locked_test": 32}
        or (old / "SKILL.md").read_text() != bundle.skill
    ):
        raise ValueError("study scope changed")
    return {
        "previous": previous(STUDY),
        "model": gw.MODEL,
        "endpoint": gw.ENDPOINT,
        "tariff": asdict(gw.PRICE),
        "settings": SETTINGS,
        "skillopt_training": skillopt_business.preview(partitions["train"]),
        "routes": ROUTES,
        "feedback_protocol": FEEDBACK_PROTOCOL,
        "development_per_round": partitions["train"],
        "manifest": bundle.manifest,
        "families": families,
        "partitions": dict(partitions),
        "agent_sha": fingerprint(agent),
        "agent_cases": len(agent),
        "agent_repeats": 2,
        "engines": {"gepa": GEPA_VERSION, "skillopt": SKILLOPT_VERSION},
        "limits": {k: asdict(v) for k, v in (("per_lane", LANE), ("text", TEXT), ("agent", AGENT))},
        "shared": "28 initial responses counted in each lane, paid once",
        "max_external_requests": 4 * LANE.requests + TEXT.requests + AGENT.requests,
        "max_micro_cny": 4 * LANE.micro_cny + TEXT.micro_cny + AGENT.micro_cny,
        "runtime": {
            p: fingerprint((ROOT / p).read_text())
            for p in (
                *EXECUTION_SOURCES,
                "packages/loop_core/llm_client.py",
                "packages/optimizers/official_gepa.py",
                "scripts/observatory_study.py",
                "scripts/observatory_execution.py",
                "scripts/evaluation_sandbox.py",
                "apps/api/app/evaluation_online.py",
                "scripts/skill_gateway.py",
                "scripts/skill_runtime.py",
                "examples/benchmark/skill-execution/grader.py",
                "examples/benchmark/skill-execution/snapshot.py",
            )
        },
    }


class Throttled(Exception):
    pass


class InterruptedResponse(ValueError):
    """A failed completion with known billable usage, without the response text."""

    def __init__(self, reason, usage):
        super().__init__(reason)
        self.usage = usage


class Provider:
    def __init__(self, out, key):
        self.out, self.key, self.lock = out, key, Lock()
        self.slots = BoundedSemaphore(3)
        self.stopped = Event()
        self.rate = Lock()
        self.next_start = 0.0
        self.client = httpx.Client(trust_env=False, timeout=120, follow_redirects=False)

    def require_available(self):
        """Do not start a paid job or reserve a model call when the account is unavailable."""
        response = self.client.get(
            "https://api.deepseek.com/user/balance",
            headers={"Authorization": "Bearer " + self.key},
        )
        if response.status_code != 200 or response.json().get("is_available") is not True:
            raise RuntimeError("DeepSeek balance unavailable; no model requests sent")

    def __call__(self, payload):
        raw = encode(payload)
        if (
            payload["model"] != gw.MODEL
            or self.key in raw
            or gw.PATHS.search(raw)
            or "expected_output" in raw
            or str(ROOT) in raw
        ):
            raise ValueError("unsafe outbound request")
        with self.slots:
            with self.rate:
                if self.stopped.wait(max(0, self.next_start - time.monotonic())):
                    raise RuntimeError("provider stopped")
                self.next_start = time.monotonic() + 0.32
            res = self.client.post(
                gw.ENDPOINT, json=payload, headers={"Authorization": "Bearer " + self.key}
            )
            if res.status_code == 429:
                with self.rate:
                    self.next_start = time.monotonic() + max(
                        5, int(res.headers.get("retry-after", "5"))
                    )
                raise Throttled()
        if res.status_code != 200:
            self.stopped.set()
            raise RuntimeError(f"DeepSeek HTTP {res.status_code}")
        data = res.json()
        choice = data["choices"][0]
        usage = data["usage"]
        receipt = {
            "id_sha": fingerprint(data["id"]),
            "request_sha": fingerprint(payload),
            "model": data["model"],
            "finish": choice.get("finish_reason", "stop"),
            "input": usage["prompt_tokens"],
            "output": usage["completion_tokens"],
            "cached": usage.get("prompt_cache_hit_tokens", 0),
        }
        with self.lock, (self.out / "provider.jsonl").open("a") as f:
            f.write(encode(receipt) + "\n")
        if data["model"] != gw.MODEL:
            raise ValueError("unexpected model or truncated response")
        # The shared Agent gateway accepts tool turns. Text edits never do.
        error = completion_error(receipt["finish"], require_stop=True)
        if error and receipt["finish"] != "tool_calls":
            raise InterruptedResponse(error, usage)
        return data


def wire(request):
    return {**request, "thinking": {"type": "disabled"}}


class Transport:
    """Each attempt reserves a full request, including failures. Only transport errors retry."""

    parallel_analysts = True

    @property
    def editor_max_tokens(self):
        return self.ledger.max_output

    def __init__(self, folder, name, limits, provider, pool):
        self.provider, self.pool = provider, pool
        self.answers = folder / (name + "-answers.jsonl")
        self.ledger = CallLedger(folder / (name + ".jsonl"), limits, gw.PRICE, 4096)
        self.ready = defaultdict(deque)
        self.shared = {}

    def dispatch(self, job, payload):
        # Reserve the larger editor ceiling even for short direct answers.
        cap = payload["max_tokens"]
        if not 0 < cap <= self.ledger.max_output:
            raise ValueError("unexpected output size")
        for attempt in range(4):
            if isinstance(self.provider, Provider) and self.provider.stopped.is_set():
                raise RuntimeError("provider stopped")
            event = self.ledger.reserve(
                job, fingerprint(payload), {**payload, "max_tokens": self.ledger.max_output}
            )
            start = time.monotonic()
            try:
                res = self.provider(payload)
            except InterruptedResponse as exc:
                self.ledger.settle(event, exc.usage, round((time.monotonic() - start) * 1000))
                raise
            except Throttled:
                self.ledger.settle(
                    event,
                    {"prompt_tokens": 0, "completion_tokens": 0},
                    round((time.monotonic() - start) * 1000),
                )
                if attempt == 3:
                    raise
                continue
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt >= 1:
                    raise
                time.sleep(1)
                continue
            self.ledger.settle(event, res["usage"], round((time.monotonic() - start) * 1000))
            if res["usage"]["completion_tokens"] > cap:
                raise ValueError("over reservation")
            choice = res["choices"][0]
            if error := completion_error(choice.get("finish_reason", "stop"), require_stop=True):
                raise ValueError(error)
            content = choice["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty response")
            with self.ledger.lock, self.answers.open("a") as f:
                f.write(
                    encode({"n": event["n"], "request_sha": event["job"], "answer": content}) + "\n"
                )
            return content

    def prefetch(self, requests, label):
        for request in requests:
            sha = fingerprint(request)
            if sha not in self.shared:
                self.ready[sha].append(self.pool.submit(self.dispatch, label, wire(request)))

    def fresh_answer(self, request):
        # The trainer explicitly requests a second observation even for identical input.
        return self.dispatch("resample", wire(request))

    def answer(self, request):
        key = fingerprint(request)
        if key in self.shared:
            return self.shared[key]
        return self.ready[key].popleft().result()

    def edit(self, step, stage, messages, parent, *, max_tokens=None):
        if stage == "gepa":
            turns = (
                [{"role": "user", "content": messages}] if isinstance(messages, str) else messages
            )
        else:
            turns = [
                {"role": role, "content": text}
                for role, text in zip(("system", "user"), messages, strict=True)
            ]
        payload = wire(
            {
                "model": gw.MODEL,
                "messages": turns,
                "temperature": 0.7,
                "max_tokens": self.editor_max_tokens if max_tokens is None else max_tokens,
            }
        )
        if stage != "gepa" and "json" in encode(turns).lower():
            payload["response_format"] = {"type": "json_object"}
        return self.dispatch(f"edit-{step}-{stage}", payload)


class BatchedLane(Lane):
    """Schedule exactly the cache misses of the existing synchronous lane in parallel."""

    def batch(self, content, partition, ids=None, *, fresh=False):
        allowed = self.train if partition == "development" else self.valid
        selected = list(ids) if ids is not None else allowed
        if not selected or not set(selected) <= set(allowed) or len(set(selected)) != len(selected):
            raise ValueError("unapproved batch")
        requests = [self.request(content, i) for i in selected]
        if fresh or (
            self.official
            and partition == "development"
            and any(fingerprint(r) in self.cache for r in requests)
        ):
            return super().batch(content, partition, ids, fresh=fresh)
        misses = {fingerprint(r): r for r in requests if fingerprint(r) not in self.cache}
        self.budget.require_batch(targets=len(misses))
        self.model.prefetch(misses.values(), partition)
        return super().batch(content, partition, ids)

    def check_messages(self, messages):
        raw = encode(messages)
        if any(self.bundle.items[i].input["观测参数"] in raw for i in self.valid):
            raise ValueError("validation leakage")


def usage(model):
    ledger = model.ledger
    if any(model.ready.values()):
        raise ValueError("unclaimed response")
    return {
        "requests": ledger.count,
        "reserved_or_spent_micro": ledger.used,
        "unsettled": len(ledger.pending),
    }


def previous(folder):
    """Count both initial batches and the interrupted single-item restart."""
    attempts = []
    bundle = Bundle(PACK)
    stages = read(PACK / "families.json")
    allowed = [
        fingerprint(
            wire(request_body(bundle, "prompt", bundle.skill.split("\n---\n", 1)[1].strip(), i))
        )
        for i, x in bundle.items.items()
        if stages[x.family] != "locked_test"
    ]
    recorded = read(CHECKPOINT / "stopped.json")
    if [t["run"] for t in recorded["traces"]] != [
        "observatory-study-01",
        "observatory-study-01-recovery",
        "observatory-study-01-continue",
    ]:
        raise ValueError("unverified prior attempts")
    for entry in recorded["traces"]:
        name = entry["run"]
        history = entry["reservations_and_usage"]
        base = folder.parent / name
        if base.exists():
            plan = read(base / "plan.json")
            if (
                fingerprint(plan) != entry["plan_sha"]
                or plan["manifest"] != bundle.manifest
                or (base / "shared.json").exists()
                or list(lines(base / "prompt-direct.jsonl")) != history
                or any(
                    (base / (n + ".jsonl")).stat().st_size
                    for n in ("prompt-gepa", "skill-direct", "skill-skillopt")
                )
            ):
                raise ValueError("previous run or ledger changed")
        reservations = [r for r in history if "reserved" in r]
        settled = {r["n"]: r["cost"] for r in history if "cost" in r}
        expected = allowed[:1] if name.endswith("-continue") else allowed
        if (
            Counter(r["job"] for r in reservations) != Counter(expected)
            or [r["n"] for r in reservations] != list(range(1, len(expected) + 1))
            or len(settled) + len(reservations) != len(history)
            or any(
                r["cost"] != gw.PRICE.cost(r["input"], r["output"]) for r in history if "cost" in r
            )
            or any(r["label"] != "shared" for r in reservations)
        ):
            raise ValueError("unexpected prior dispatch")
        attempts.append(
            {
                "run": name,
                "requests": len(reservations),
                "settled": len(settled),
                "settled_micro": sum(settled.values()),
                "ledger_sha": fingerprint(history),
                "reserved_or_spent_micro": sum(
                    settled.get(r["n"], r["reserved"]) for r in reservations
                ),
            }
        )
    totals = {
        "attempts": attempts,
        **{
            k: sum(a[k] for a in attempts)
            for k in ("requests", "settled", "settled_micro", "reserved_or_spent_micro")
        },
    }
    if totals != recorded["ledger"] or totals["requests"] != 57:
        raise ValueError("unverified previous spend")
    return totals


def train(folder, bundle, runs, provider, pool):
    prior = previous(folder)
    write(folder / "previous.json", prior)
    cap = Limits(
        LANE.requests - prior["requests"], LANE.micro_cny - prior["reserved_or_spent_micro"]
    )
    training = copy(bundle)
    training.items = {
        b.case.case: bundle.items[b.case.case]
        for b in runs["prompt"][1]
        if b.partition != "locked_test"
    }
    training.tasks = {i: bundle.tasks[i] for i in training.items}
    models = {}
    lanes = {}
    for target, arms in ROUTES.items():
        visible = tuple(b for b in runs[target][1] if b.partition != "locked_test")
        for engine in arms:
            key = target + "-" + engine
            model = models[key] = Transport(folder, key, cap, provider, pool)
            lanes[key] = BatchedLane(training, visible, target, engine, SETTINGS, model)
    owner = models["prompt-direct"]
    seed = lanes["prompt-direct"].versions[0]
    base = [lanes["prompt-direct"].request(seed, i) for i in training.items]
    if base != [lanes["skill-direct"].request(seed, i) for i in training.items]:
        raise ValueError("seed messages differ")
    # One real planned item first. A missing balance cannot fan out to a whole batch.
    owner.prefetch(base[:1], "shared")
    shared = {fingerprint(base[0]): owner.answer(base[0])}
    owner.prefetch(base[1:], "shared")
    shared.update({fingerprint(r): owner.answer(r) for r in base[1:]})
    write(folder / "shared.json", shared)
    cost = usage(owner)
    print("shared", cost, flush=True)
    for model in models.values():
        model.shared = shared
        if model is not owner:
            model.ledger.limits = Limits(
                cap.requests - cost["requests"], cap.micro_cny - cost["reserved_or_spent_micro"]
            )

    def run(key):
        lane = lanes[key]
        result = asyncio.run(lane.search())
        result["meter"] = usage(lane.model)
        write(folder / (key + ".json"), result)
        print(key, result["milestones"], result["meter"], flush=True)
        return result

    with ThreadPoolExecutor(max_workers=4) as workers:
        futures = {k: workers.submit(run, k) for k in lanes}
        frozen = {
            t: {arm: futures[t + "-" + arm].result() for arm in arms} for t, arms in ROUTES.items()
        }
    write(folder / "training.json", frozen)
    write(
        folder / "frozen.json",
        {
            "training_sha": fingerprint(frozen),
            "shared": cost,
            "snapshots": {t: snapshots(g)[1] for t, g in frozen.items()},
        },
    )
    return frozen


def test_text(folder, bundle, runs, project, db, frozen, provider, pool):
    seal = read(folder / "frozen.json")
    if fingerprint(frozen) != seal["training_sha"]:
        raise ValueError("training mismatch")
    locked = [b.case.case for b in runs["prompt"][1] if b.partition == "locked_test"]
    budget, total = acceptance_budget(frozen, SETTINGS, len(locked))
    write(
        folder / "opened.json",
        {"frozen_sha": fingerprint(seal), "questions": len(locked), "target": total},
    )
    transport = Transport(folder, "acceptance", TEXT, provider, pool)
    api = answer_model(bundle, SETTINGS)
    results = {}
    for target, group in frozen.items():
        bodies, aliases = snapshots(group)
        if aliases != seal["snapshots"][target]:
            raise ValueError("unfrozen body")
        # Only prefetch within this frozen target. Repeated answers are never cached.
        requests = [
            request_body(bundle, target, body, i, api=api)
            for i in locked
            for _ in range(SETTINGS["acceptance_repeats"])
            for body in bodies.values()
        ]
        transport.prefetch(requests, "test-" + target)
        results[target] = accept(
            db,
            project,
            runs[target][0].id,
            target,
            bundle,
            locked,
            group,
            SETTINGS,
            transport,
            budget,
        )
        write(folder / (target + "-acceptance.json"), results[target])
        print(
            target, "accepted trials", len(results[target]["trials"]), usage(transport), flush=True
        )
    db.commit()
    if budget.state.calls != {"target": total} or fingerprint(frozen) != seal["training_sha"]:
        raise ValueError("acceptance drift")
    result = {
        "meter": usage(transport),
        "targets": results,
        "frozen_sha": fingerprint(seal),
        "shared_training": seal["shared"],
        "assessments": {
            target: assess_runs(
                group,
                results[target],
                SETTINGS["critical"],
                shared=seal["shared"],
                owner="direct" if target == "prompt" else None,
            )
            for target, group in frozen.items()
        },
    }
    write(folder / "text.json", result)
    return result


def run(folder, plan, provider):
    if fingerprint(plan) != fingerprint(protocol()) or previous(folder) != plan["previous"]:
        raise ValueError("unconfirmed scope or unmatched prior spend")
    bundle = Bundle(PACK)
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    with Session(engine) as db, ThreadPoolExecutor(max_workers=4) as pool:
        project, runs = bind(db, bundle, {**SETTINGS, "families": plan["families"]})
        frozen = train(folder, bundle, runs, provider, pool)
        if fingerprint(protocol()) != fingerprint(plan):
            raise ValueError("protocol changed")
        return test_text(folder, bundle, runs, project, db, frozen, provider, pool)


def credential():
    from dotenv import dotenv_values

    key = dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
    if not key:
        raise ValueError("missing DeepSeek key")
    return key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    plan = protocol()
    seal = fingerprint(plan)
    if not args.confirm:
        print(encode(plan), seal)
    else:
        if args.confirm != seal:
            raise ValueError("changed plan")
        provider = Provider(STUDY, credential())
        try:
            provider.require_available()
            STUDY.mkdir(mode=0o700, exist_ok=False)
            write(STUDY / "plan.json", plan)
            run(STUDY, plan, provider)
        finally:
            provider.client.close()
