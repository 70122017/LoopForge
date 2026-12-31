"""One prospective comparison. Default invocation runs the offline trainer only."""

import argparse
import asyncio
import json
import logging
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.core.database import Base
from packages.adapters.protocol import AdapterRequest
from packages.benchmark.cash_direct import Grader, score
from packages.benchmark.cash_receipts import UNSAFE
from packages.benchmark.cross_skill import search
from packages.benchmark.epoch_cases import DATA, GOALS, cases
from packages.benchmark.finqa_g02_search import ENDPOINT, GuardedTransport, StopSearch
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import MODEL, ROOT, RefundMeter, require, write
from packages.experiments.runner import drain
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from packages.optimizers import SKILLOPT_VERSION, check_skillopt

OUT = ROOT / "benchmark_runs/epoch-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-25/epoch-study"
ARMS = {"A": (1, 0), "B": (3, 0), "C": (3, 20)}
SEEDS = (17, 41)
SETTINGS = {"target": [0, 192], "optimizer": [0.7, 4096]}
SPLITS = {"train": 20, "validation": 12, "locked_test": 20}
CAP = 1_250_000
TEST_CAP = 1_500_000
GRADER = Grader(kind="json")


def plan():
    tasks = {}
    for name, goal in GOALS.items():
        seed = (DATA / name).with_suffix(".md").read_text().strip()
        rows = cases(name)
        require(Counter(c["partition"] for c in rows.values()) == SPLITS, "split")
        require(len({r["question"] for r in rows.values()}) == 52, "duplicate")
        families = {}
        for r in rows.values():
            require(
                families.setdefault(r["family_id"], r["partition"]) == r["partition"],
                "family overlap",
            )
            require(len(GRADER.reference(r["expected_answer"])) == 5, "fields")
        tasks[name] = {
            "seed": seed,
            "protected": [seed.splitlines()[-1]],
            "goal": goal,
            "cases": rows,
            "settings": SETTINGS,
        }
    return {
        "tasks": tasks,
        "arms": ARMS,
        "seeds": SEEDS,
        "model": MODEL,
        "endpoint": ENDPOINT,
        "skillopt": SKILLOPT_VERSION,
        "hard": True,
        "meta": False,
        "slow_gate": True,
        "steps": 6,
        "slow_policy": "mixed",
        "thinking": False,
        "max_micro_per_training": CAP,
        "max_micro_per_test_task": TEST_CAP,
        "max_requests": 5000,
        "max_micro": 18_000_000,
        "target_max": {"A": 224, "B": 224, "C": 388},
        "optimizer_max": 72,
        "accepted": "official only; first, final and last completed decision within min(A,B,C) training cost per task and seed",
        "evaluation": "only after all frozen; one answer per unique text per held-out question; no test retries",
        "delivery": "gain vs original without new errors or losses on any of five keys; no incomplete training",
        "stability": "two training seeds, compare paired new failures, lost correct keys and disagreement; no inference on sampling noise",
        "retry": "at most two transient failures per training job, one identical retry per failure, no test retries",
        "stop": "official decisions, site protection/target, six ordinary steps, caps. No manual repair.",
    }


def post(system, user):
    return {
        "model": MODEL,
        "temperature": 0,
        "max_tokens": 192,
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }


def reservation(body, data):
    # Same UTF-8 bound as Meter.send, including two message wrappers.
    return 2 * (len(body) + 1024 + 128 * len(data["messages"])) + 8 * data["max_tokens"]


class Single(RefundMeter):
    """Reuse the project's endpoint, completion and usage checks per prepaid request."""

    def check_scope(self, arm, role, allowed, data):
        return arm


class Study:
    train_count = 20
    replay_original = False

    def __init__(self, path, p, arm, seed, mode, slots, *, frozen=None):
        self.directory = path
        self.p, self.arm, self.seed, self.mode = p, arm, seed, mode
        self.slots = slots
        self.frozen = frozen
        self.qid = {r["question"]: k for k, r in p["cases"].items()}
        self.rows = []
        self.used = 0
        self.calls = Counter()
        self.cap = TEST_CAP if frozen else CAP
        self.limits = {
            "max_rounds": 6,
            "max_candidates_per_round": 2,
            "max_target_calls": 380 if frozen else 388 if arm == "C" else 224,
            "max_optimizer_calls": 72,
            "max_tokens": 4_000_000,
            "max_seconds": 7200,
        }
        self.run = None
        self.retries = []
        self.seen = set()
        self.pending = None
        self.reserved = 0
        self.blocked_batch = None
        self.directory.mkdir(exist_ok=False, parents=True)

    @property
    def round(self):
        return self.run.current_round if self.run else 0

    async def target_batch(self, jobs, payload, execute, width):
        """Reserve one complete partition before dispatch, including queued windows."""
        require(self.pending is None, "overlapping batches")
        if not self.replay_original:
            if self.calls["target"] + len(jobs) > self.limits["max_target_calls"]:
                raise ResourceBudgetExhausted("max_target_calls")
            pending = Counter()
            total = 0
            for job in jobs:
                data = payload(job)
                body = httpx.Request("POST", ENDPOINT, json=data).content
                cost = reservation(body, data)
                pending[digest(data), cost] += 1
                total += cost
            if self.used + total > self.cap:
                self.blocked_batch = {
                    "targets": len(jobs),
                    "required_micro": total,
                    "remaining_micro": self.cap - self.used,
                }
                raise ResourceBudgetExhausted("CNY")
            self.pending, self.reserved = pending, total
        try:
            results = []
            for start in range(0, len(jobs), width):
                results.extend(await drain(execute(job) for job in jobs[start : start + width]))
            require(not self.reserved, "incomplete prepaid batch")
            return results
        finally:
            self.pending, self.reserved = None, 0

    def prepare(self, runner):
        # Prefetch a complete batch, then use site persistence and scoring in case order.
        # No concurrent SQLAlchemy writes or changes to the trainer.
        parent = runner._execute_against_cases
        tracker = BudgetTracker(BudgetConfig(**self.limits))

        async def execute(db, run, adapter, version, test_cases, **kw):
            self.run = run
            tracker.require_batch(targets=len(test_cases))
            reqs = [
                AdapterRequest(
                    run_id=str(run.id),
                    case_id=str(tc.id),
                    artifact_type="skill",
                    artifact_content=version.content,
                    input={"question": tc.question},
                )
                for tc in test_cases
            ]

            def payload(req):
                data = post(req.artifact_content, req.input["question"])
                data["temperature"] = 0.0  # Classifier adapter sends a JSON float.
                return data

            results = await self.target_batch(reqs, payload, adapter.execute, 6)
            by_id = {r.case_id: x for r, x in zip(reqs, results, strict=True)}

            class Batch:
                async def execute(self, request):
                    return by_id.pop(request.case_id)

            return await parent(db, run, Batch(), version, test_cases, **kw)

        runner._execute_against_cases = execute
        return tracker

    def scope(self, data, role, allowed):
        require(
            [m["role"] for m in data["messages"]] == ["system", "user"]
            and not UNSAFE.search(canonical(data))
            and data["response_format"] == {"type": "json_object"}
            and "seed" not in data
            and [data["temperature"], data["max_tokens"]] == SETTINGS[role],
            "unexpected payload",
        )
        system, user = [m["content"] for m in data["messages"]]
        if role == "target":
            require(
                user in allowed
                and user in self.qid
                and all(text in system for text in self.p["protected"]),
                "wrong target",
            )
            idx = self.qid[user]
            if self.frozen:
                pair = (digest(system), idx)
                require(
                    idx.startswith("T")
                    and system in self.frozen.values()
                    and pair not in self.seen,
                    "invalid test",
                )
                self.seen.add(pair)
            else:
                require(not idx.startswith("T"), "locked question")
            return idx
        require(
            not self.frozen
            and all(q not in user + system for q, k in self.qid.items() if not k.startswith("D")),
            "leak",
        )
        return None

    def simulate(self, request, idx):
        return mock_response(request, idx, self)

    async def send(self, arm, role, allowed, request, send):
        data = json.loads(request.content)
        idx = self.scope(data, role, allowed)
        # No await between checking and reserving. Independent ledgers have disjoint caps.
        reserve = reservation(request.content, data)
        if self.pending is not None:
            key = (digest(data), reserve)
            require(role == "target" and self.pending[key] > 0, "unreserved request")
            self.pending[key] -= 1
            self.reserved -= reserve
        if self.used + self.reserved + reserve > self.cap:
            raise ResourceBudgetExhausted("CNY")
        if self.calls[role] >= self.limits[f"max_{role}_calls"]:
            raise ResourceBudgetExhausted(f"max_{role}_calls")
        self.calls[role] += 1
        self.used += reserve
        n = len(self.rows) + 1
        self.rows.append(None)
        path = self.directory / f"call-{n:03}"
        path.mkdir()
        if self.mode == "mock":

            async def send(req):
                return self.simulate(req, idx)

        record = Single(path)
        record.limit_micro_cny = reserve
        record.per_arm = {"target": 1, "optimizer": 1}
        async with self.slots:
            try:
                response = await record.send(self.arm, role, allowed, request, send)
            except StopSearch as exc:
                transient = str(exc).startswith(
                    (
                        "no confirmed receipt: ReadTimeout",
                        "no confirmed receipt: ReadError",
                        "no confirmed receipt: Connect",
                        "no confirmed receipt: RemoteProtocol",
                        "provider HTTP 429",
                        "provider HTTP 5",
                    )
                )
                if (
                    self.frozen
                    or not transient
                    or len(self.retries) >= 2
                    or self.used + self.reserved + reserve > self.cap
                ):
                    raise
                self.retries.append({"before": n, "reserve": reserve, "error": str(exc)})
                self.used += reserve
                retry_dir = path / "retry"
                retry_dir.mkdir()
                record = Single(retry_dir)
                record.limit_micro_cny = reserve
                await asyncio.sleep(2)
                response = await record.send(self.arm, role, allowed, request, send)
        row = record.receipts[0]
        self.used += record.used - reserve
        row.update(
            n=n,
            case=idx,
            cost=record.used + sum(x["reserve"] for x in self.retries if x["before"] == n),
            system_sha=digest(data["messages"][0]["content"]),
            step=self.round,
        )
        self.rows[n - 1] = row
        write(path / "meta.json", row)
        return response


def mock_response(req, idx, study):
    system, user = [m["content"] for m in json.loads(req.content)["messages"]]
    if idx:
        ok = int(idx[1:]) % 2 or ("改进" in system and int(idx[1:]) == 2)
        ans = study.p["cases"][idx]["expected_answer"] if ok else "{}"
    elif "strategic skill advisor" in system:
        ans = canonical({"reasoning": "test", "slow_update_content": f"改进 {study.round}"})
    elif "update-size controller" in system:
        ans = canonical({"learning_rate": 1, "reasoning": "mock"})
    elif "0-based indices" in user:
        ans = canonical({"selected_indices": [0]})
    else:
        patch = {"edits": [{"op": "append", "content": f"建议{study.round}"}], "reasoning": "mock"}
        ans = canonical({"patch": patch, "edits": patch["edits"]})
    return httpx.Response(
        200,
        request=req,
        json={
            "model": MODEL,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "choices": [{"finish_reason": "stop", "message": {"content": ans}}],
        },
    )


async def train(
    study,
    key,
    *,
    single_epoch_sar=None,
    failure_only=False,
    guide_edits=False,
    skill_update_mode="patch",
    skillopt_prompt_profile="official",
    development_basis=None,
    minibatch_size=None,
):
    start = time.monotonic()
    epochs, slow = ARMS[study.arm] if single_epoch_sar is None else (1, 0)
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        result = await search(
            sessionmaker(bind=engine),
            study,
            key,
            study=study,
            failure_only=failure_only,
            skill_update_mode=skill_update_mode,
            skillopt_prompt_profile=skillopt_prompt_profile,
            development_basis=development_basis,
            minibatch_size=minibatch_size,
            guide_edits=guide_edits,
            epochs=epochs,
            slow_samples=slow,
            skill_aware=bool(single_epoch_sar),
            legacy_appendix_protocol=getattr(study, "legacy_appendix_protocol", False),
            archive_adapter=getattr(study, "archive_adapter", False),
            replay_native_v1=study.mode != "live" and getattr(study, "replay_native_v1", False),
            replay_strict_responses=study.replay_original,
            report_protection=study.p.get("protection_audit", False),
        )
    finally:
        engine.dispose()
    trace = result["trace"]
    require(trace["selection"] == "skillopt.evaluate_gate:hard", "wrong gate")
    rows = study.rows
    require(
        sum(x["cost"] for x in rows) == study.used
        and all(not x["case"] or not x["case"].startswith("T") for x in rows),
        "invalid training log",
    )
    if "rewrite_usage" in trace:
        # The isolated trainer issues optimizer calls serially. Attribute the
        # existing ledger costs (including retry reservations), never reprice.
        costs = 0
        editors = (row for row in rows if row["role"] == "optimizer")
        calls = ((e["round"], c) for e in events(result) for c in e["calls"])
        for (step, call), row in zip(calls, editors, strict=True):
            require(
                (step, call["input_tokens"], call["output_tokens"])
                == (row["step"], row["input"], row["output"]),
                "optimizer receipt mismatch",
            )
            if call["stage"] == "rewrite":
                call.update(receipt=row["n"], peak_uncached_micro_cny=row["cost"])
                costs += row["cost"]
        trace["rewrite_usage"]["peak_uncached_micro_cny"] = costs
    result["receipts"] = rows
    if study.blocked_batch:
        result["blocked_batch"] = study.blocked_batch
    result["retries"] = study.retries
    result["seconds"] = round(time.monotonic() - start, 2)
    write(study.directory / "search.json", result)
    return result


def events(result):
    trace = result["trace"]
    return sorted(
        [*trace["attempts"], *trace.get("slow_updates", [])],
        key=lambda a: (a["round"], "positions" in a),
    )


def checkpoints(result, p):
    """Reconcile direct receipts with site batches before any held-out call."""
    ids = [idx for idx in p["cases"] if not idx.startswith("T")]
    batches = iter(result["trace"]["batches"])
    queue = []
    total = 0
    accepted = []
    decisions = {e.get("candidate_id"): e for e in events(result) if e.get("candidate_id")}
    for r in result["receipts"]:
        total += r["cost"]
        if result.get("interrupted") and r["n"] >= result["interrupted"]["start"]:
            require(r["role"] == "target" and not queue, "invalid partial batch")
            r["phase"] = "incomplete"
            continue
        if r["role"] != "target":
            continue
        if not queue:
            batch = next(batches)
            queue = list(zip(batch["case_ids"], batch["scores"], strict=True))
        pos, ok = queue.pop(0)
        require(ids[pos - 1] == r["case"], "batch order mismatch")
        case = p["cases"][r["case"]]
        require(int(GRADER.grade(r["content"], case["expected_answer"])[0]) == ok, "score mismatch")
        r["phase"] = batch["partition"]
        cid = batch["candidate_id"]
        if not queue and cid and batch["partition"] == "validation":
            event = decisions[cid]
            require(r["system_sha"] == digest(result["versions"][str(cid)]), "candidate mismatch")
            action = event["upstream_action"]
            require(
                (event["decision"] == "accepted") == action.startswith("accept"), "gate override"
            )
            if action.startswith("accept"):
                accepted.append((total, cid))
    total += sum(a["reserved_micro_cny"] for a in result.get("unconfirmed", []))
    require(
        not queue and next(batches, None) is None and total == result["peak_uncached_micro_cny"],
        "not reconciled",
    )
    require((accepted[-1][1] if accepted else None) == result["retained"], "selection drift")
    return accepted


def slow_versions(run, original):
    """Verify the working parent, including the upstream epoch-one placeholder."""
    from skillopt.optimizer.slow_update import inject_empty_slow_update_field

    versions = {}
    for action in run["trace"].get("slow_updates", []):
        if action["decision"] != "accepted":
            continue
        step = action["round"]
        cid = action["parent_candidate_id"]
        parent = run["versions"][str(cid)] if cid else original
        if action["parent_version_id"] == run["trace"].get("placeholder_version_id"):
            parent = inject_empty_slow_update_field(parent)
        child = run["versions"][str(action["candidate_id"])]
        requests = [
            r for r in run["receipts"] if r["step"] == step and r.get("phase") == "rollout_curr"
        ]
        require(
            len(requests) == len(action["positions"])
            and all(r["system_sha"] == digest(parent) for r in requests),
            "working parent drift",
        )
        require(
            action["upstream_action"].startswith("accept") and parent != child, "invalid slow pair"
        )
        versions[f"slow-{step}-parent"] = parent
        versions[f"slow-{step}-child"] = child
    return versions


def freeze(results, p, seeds):
    frozen = {"original": p["seed"]}
    knots = {}
    for seed in seeds:
        trio = {a: results[f"{seed}-{a}"] for a in ARMS}
        common = min(r["peak_uncached_micro_cny"] for r in trio.values())
        knots[str(seed)] = common
        for arm, r in trio.items():
            accepted = checkpoints(r, p)
            matched = [cid for cost, cid in accepted if cost <= common]
            versions = {
                "first": accepted[0][1] if accepted else None,
                "final": r["retained"],
                "common": matched[-1] if matched else None,
            }
            for label, cid in versions.items():
                frozen[f"{seed}-{arm}-{label}"] = r["versions"][str(cid)] if cid else p["seed"]
            if "prior_pairs" in p and arm == "C":
                for label, text in slow_versions(r, p["seed"]).items():
                    frozen[f"{seed}-{arm}-{label}"] = text
    frozen.update(p.get("prior_pairs", {}))
    return {"texts": frozen, "common_micro": knots}


async def acceptance(study, key, *, size=20):
    texts = list(dict.fromkeys(study.frozen.values()))
    rows = {digest(t): {} for t in texts}
    tests = [(idx, c) for idx, c in study.p["cases"].items() if idx.startswith("T")]
    require(len(tests) == size and texts, "wrong test size")
    transport = GuardedTransport(study, "test", "target", set(study.qid))
    async with httpx.AsyncClient(
        transport=transport,
        headers={"Authorization": "Bearer " + key},
        trust_env=False,
        timeout=120,
    ) as client:

        def payload(job):
            return post(job[0], job[2]["question"])

        async def one(job):
            t, idx, c = job
            resp = await client.post(ENDPOINT, json=payload(job))
            rows[digest(t)][idx] = score(GRADER, c, resp.json()["choices"][0]["message"]["content"])

        # Each held-out question is a batch across the distinct frozen versions.
        jobs = [
            (t, idx, c)
            for i, (idx, c) in enumerate(tests)
            for t in texts[i % len(texts) :] + texts[: i % len(texts)]
        ]
        for j in range(0, len(jobs), len(texts)):
            await study.target_batch(jobs[j : j + len(texts)], payload, one, 12)
    require(len(study.seen) == len(texts) * size == len(study.rows), "missing test")
    return {"rows": rows, "receipts": study.rows}


def changes(previous, current, *, size=20):
    require(len(previous) == len(current) == size and previous.keys() == current.keys(), "unpaired")

    def checks(r):
        return {k[1:] for k in r["checks"] if k.startswith("/")}

    lost = {i: sorted(checks(previous[i]) - checks(current[i])) for i in previous}
    return {
        "correct": sum(r["ok"] for r in current.values()),
        "fixed": [i for i in previous if current[i]["ok"] > previous[i]["ok"]],
        "regressed": [i for i in previous if current[i]["ok"] < previous[i]["ok"]],
        "lost": {i: v for i, v in lost.items() if v},
        "fields": sum(map(len, lost.values())),
    }


def summarize(results, locked, test, seeds):
    def get(k):
        return test["rows"][digest(locked["texts"][k])]

    original = get("original")
    out = {
        "original": changes(original, original)["correct"],
        "common_micro": locked["common_micro"],
        "runs": {},
        "paired": {},
    }
    for seed in seeds:
        for arm in ARMS:
            tag = f"{seed}-{arm}"
            r = results[tag]
            comparison = changes(original, get(tag + "-final"))
            out["runs"][tag] = {
                "initial": changes(original, get(tag + "-first")),
                "final": comparison,
                "after_first": changes(get(tag + "-first"), get(tag + "-final")),
                "common": changes(original, get(tag + "-common")),
                "cost": r["peak_uncached_micro_cny"],
                "stop": r["stop"],
                "passed": bool(
                    r["stop"]
                    in ("target_reached", "max_rounds_reached", "no_supported_prompt_change")
                    and comparison["fixed"]
                    and not comparison["regressed"]
                    and not comparison["lost"]
                    and all(
                        e["decision"]
                        not in (
                            "invalid_response",
                            "unsafe_edit",
                            "execution_error",
                            "budget_exhausted",
                        )
                        for e in events(r)
                    )
                ),
                "trajectory": [
                    (e["round"], "slow" if "positions" in e else "step", e["decision"])
                    for e in events(r)
                ],
            }
        for left, right in ("AB", "BC", "AC"):
            for kind in ("final", "common"):
                out["paired"][f"{seed}-{left}{right}-{kind}"] = changes(
                    get(f"{seed}-{left}-{kind}"), get(f"{seed}-{right}-{kind}")
                )
    if len(seeds) == 2:
        for arm in ARMS:
            a, b = (get(f"{seed}-{arm}-final") for seed in seeds)
            out["paired"][f"repeat-{arm}"] = changes(a, b)
    return out


async def conduct(directory, protocol, key, mode):
    seeds = protocol["seeds"]
    # Training requests = 2 tasks x 2 repeats x (224+224+388 + 3x72 + 3x2).
    # Plus two historical texts and up to two new slow pairs per C run.
    k = len(seeds)
    versions = 1 + 9 * k + (2 + 4 * k if protocol.get("paired_slow") else 0)
    require(
        k in (1, 2)
        and 2 * k * (224 * 2 + 388 + 3 * 74) + 40 * versions <= protocol["max_requests"],
        "request caps",
    )
    require(
        6 * k * protocol["max_micro_per_training"] + 2 * protocol["max_micro_per_test_task"]
        <= protocol["max_micro"],
        "cost caps",
    )
    slots = asyncio.Semaphore(24)
    all_results = {name: {} for name in GOALS}
    write(directory / "plan.json", protocol)

    async def run(name, seed, arm):
        tag = f"{seed}-{arm}"
        study = Study(directory / name / tag, protocol["tasks"][name], arm, seed, mode, slots)
        study.cap = protocol["max_micro_per_training"]
        result = await train(study, key)
        all_results[name][tag] = result
        print(
            name,
            tag,
            result["stop"],
            len(study.rows),
            study.used,
            [(r["round"], r["decision"]) for r in events(result)],
            flush=True,
        )

    tasks = [run(name, seed, a) for seed in seeds for name in GOALS for a in ARMS]
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, Exception):
            raise outcome
    await finish(directory, protocol, key, mode, all_results)


async def finish(directory, protocol, key, mode, all_results):
    seeds = protocol["seeds"]
    k = len(seeds)
    slots = asyncio.Semaphore(12)
    frozen = {n: freeze(all_results[n], protocol["tasks"][n], seeds) for n in GOALS}
    version_limit = 1 + 9 * k + (2 + 4 * k if protocol.get("paired_slow") else 0)
    require(all(len(v["texts"]) <= version_limit for v in frozen.values()), "too many texts")
    write(directory / "freeze.json", frozen)
    print(
        "frozen",
        digest(frozen),
        {n: len(set(t["texts"].values())) for n, t in frozen.items()},
        flush=True,
    )
    for n in GOALS:
        study = Study(
            directory / n / "test",
            protocol["tasks"][n],
            "test",
            None,
            mode,
            slots,
            frozen=frozen[n]["texts"],
        )
        study.cap = protocol["max_micro_per_test_task"]
        study.limits["max_target_calls"] = 20 * version_limit
        test = await acceptance(study, key)
        write(study.directory / "test.json", test)
        report = summarize(all_results[n], frozen[n], test, seeds)
        write(directory / n / "summary.json", report)
        print(
            n,
            report["original"],
            [
                (tag, r["final"]["correct"], r["final"]["fields"])
                for tag, r in report["runs"].items()
            ],
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    check_skillopt()
    protocol = plan()
    if args.once:
        protocol.update(
            seeds=SEEDS[:1], max_requests=2600, max_micro=10000000, max_micro_per_test_task=1250000
        )
    print("protocol", digest(protocol), flush=True)
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(protocol) and not OUT.exists() and not ARCHIVE.exists(),
            "repeated run or protocol drift",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project credential",
        )
        OUT.mkdir(parents=True, mode=0o700, exist_ok=False)
        asyncio.run(conduct(OUT, protocol, key, "live"))
    else:
        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(conduct(Path(tmp), protocol, "offline", "mock"))


if __name__ == "__main__":
    main()
