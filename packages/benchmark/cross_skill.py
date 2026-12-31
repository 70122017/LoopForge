"""Two independent SkillOpt vs direct Skill experiments. Offline unless --live is pinned."""

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path
from typing import ClassVar

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.core.database import Base
from apps.api.app.models import Run
from packages.benchmark.cash_direct import (
    EDITOR,
    Grader,
    count,
    delta,
    feedback,
    protection,
    score,
    usage,
)
from packages.benchmark.cash_receipts import UNSAFE, ask
from packages.benchmark.cross_cases import DATA, GOALS, cases
from packages.benchmark.finqa_g02_search import ENDPOINT, StopSearch, guarded_runner
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_refund import MODEL, ROOT, RefundMeter, require, write
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from packages.loop_core.llm_client import LLMConfig
from packages.optimizers import SKILLOPT_VERSION
from packages.optimizers.skillopt_bridge import run_skillopt

OUT = ROOT / "benchmark_runs/cross-skill-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-24"
LIMITS = {
    "max_rounds": 7,
    "max_candidates_per_round": 1,
    "max_target_calls": 192,
    "max_optimizer_calls": 56,
    "max_tokens": 800000,
    "max_seconds": 2400,
}


def plan(name):
    seed = (DATA / name / "SKILL.md").read_text().strip()
    return {
        "name": name,
        "seed": seed,
        "goal": GOALS[name],
        "protected": [seed.splitlines()[-1]],
        "model": MODEL,
        "settings": {"optimizer": [0.7, 4096], "target": [0, 192]},
        "editor": EDITOR,
        "cases": cases(name),
        "grader": {"kind": "json"},
        "limits": LIMITS,
        "search_cap": 325300,
        "shared_and_test": 180000,
        "total_cap": 830600,
        "skillopt": SKILLOPT_VERSION,
        "gate": "hard",
        "stop": "target, unchanged, no evidence, round limit or budget. Reserve previous complete round before starting another.",
        "primary": "paired exact JSON, official vs direct on 24 never used cases, separately per skill",
        "delivery": "gain vs original, no lost items or fields, protected output and complete run",
        "retry": "one same-request retry for malformed editor JSON. No target retries.",
        "acceptance": "original, direct, official, deduplicated and rotated by case, once after freeze",
    }


class TrialMeter(RefundMeter):
    per_arm: ClassVar = {"target": 192, "optimizer": 56}
    limit_calls = 544

    def __init__(self, path, p, replay=None):
        super().__init__(path, replay)
        self.p = p
        self.questions = {c["question"]: c["partition"] for c in p["cases"].values()}
        self.limit_micro_cny = p["shared_and_test"]
        self.frozen = None
        self.seen = set()
        self.starts = []
        self.start_cost = 0

    def phase(self):
        if self.frozen is not None:
            return "test"
        if len(self.receipts) < 24:
            return "shared"
        return self.path_name

    def begin_search(self, name):
        self.path_name = name
        self.starts = []
        self.start_cost = self.used
        self.limit_micro_cny = self.used + self.p["search_cap"]

    def begin_round(self):
        if self.starts and self.limit_micro_cny - self.used < self.used - self.starts[-1]:
            raise ResourceBudgetExhausted("previous_round_cost")
        self.starts.append(self.used)

    def check_scope(self, arm, role, allowed, data):
        msgs = data["messages"]
        phase = self.phase()
        require(
            [m["role"] for m in msgs] == ["system", "user"]
            and [data["temperature"], data["max_tokens"]] == self.p["settings"][role]
            and data["response_format"] == {"type": "json_object"}
            and not UNSAFE.search(canonical(data))
            and "seed" not in data,
            "request",
        )
        system, user = [m["content"] for m in msgs]
        if role == "target":
            require(user in allowed and self.p["protected"][0] in system, "target scope")
            if phase == "test":
                require(
                    self.questions[user] == "locked_test"
                    and system in self.frozen.values()
                    and (system, user) not in self.seen,
                    "acceptance leak or repeat",
                )
                self.seen.add((system, user))
            else:
                require(
                    self.questions[user] != "locked_test"
                    and (phase != "shared" or system == self.p["seed"]),
                    "training leak",
                )
        else:
            require(
                phase in ("site", "direct")
                and all(
                    q not in system + user for q, part in self.questions.items() if part != "train"
                ),
                "editor scope",
            )
            if phase == "direct":
                require(
                    system == self.p["editor"]
                    and all(q in user for q, s in self.questions.items() if s == "train"),
                    "missing developer evidence",
                )
        return phase

    async def send(self, arm, role, allowed, request, send):
        if len(self.receipts) == 24 and not self.starts:
            raise ValueError("round not initialized")
        if len(self.receipts) == 24:
            self.starts[0] = self.used
            self.start_cost = self.used
            self.limit_micro_cny = self.used + self.p["search_cap"]
        phase = self.phase()
        for attempt in range(2):
            try:
                response = await super().send(arm, role, allowed, request, send)
            except StopSearch as exc:
                if str(exc) == "request or CNY budget would be exceeded" and phase in (
                    "site",
                    "direct",
                ):
                    self.stopped = False
                    raise ResourceBudgetExhausted("CNY") from exc
                raise
            if getattr(self, "resume_live", False) and len(self.receipts) == self.resume_live:
                self.replay = None
            row = self.receipts[-1]
            row.update(phase=phase, messages=json.loads(request.content)["messages"])
            write(self.directory / f"request-{row['n']:03}.json", row)
            if role == "optimizer" and not attempt:
                try:
                    json.loads(row["content"])
                except json.JSONDecodeError:
                    continue
            return response


class TrialBudget(BudgetTracker):
    def __init__(self, meter):
        super().__init__(BudgetConfig(**LIMITS))
        self.meter = meter

    def start_round(self):
        self.meter.begin_round()
        super().start_round()


async def search(
    factory,
    meter,
    key,
    *,
    study=None,
    failure_only=False,
    skill_update_mode="patch",
    skillopt_prompt_profile="official",
    verify_suggestions=False,
    mixed_case_count=0,
    repeat_mode="off",
    history_probes=False,
    train_batch_size=None,
    skill_aware_gate_appendix=None,
    **adapter_options,
):
    """Use frozen historical defaults unless an isolated study supplies its own split."""
    limits = study.limits if study else LIMITS
    split = study.train_count if study else 12
    p = meter.p
    optimizer = {
        "engine": "skillopt",
        **({"failure_only": True} if failure_only else {}),
        **({"skill_update_mode": skill_update_mode} if skill_update_mode != "patch" else {}),
        "protected_text": p["protected"],
        "max_target_calls": limits["max_target_calls"],
        "max_optimizer_calls": limits["max_optimizer_calls"],
    }
    if skill_aware_gate_appendix is not None:
        optimizer.update(
            skill_aware=adapter_options.get("skill_aware", False),
            skill_aware_gate_appendix=skill_aware_gate_appendix,
        )
    if verify_suggestions or mixed_case_count:
        optimizer.update(verify_suggestions=verify_suggestions, mixed_case_count=mixed_case_count)
    if repeat_mode != "off" or history_probes:
        optimizer.update(repeat_mode=repeat_mode, history_probes=history_probes)
    if train_batch_size is not None:
        optimizer["train_batch_size"] = train_batch_size
        # The supervised runner slices at 'split'. Never rely on input dict
        # order to keep validation records out of rotating development batches.
    if skillopt_prompt_profile != "official":
        optimizer["skillopt_prompt_profile"] = skillopt_prompt_profile
    rows = [
        {"question": r["question"], "expected_answer": r["expected_answer"]}
        for r in p["cases"].values()
        if r["partition"] != "locked_test"
    ]
    if train_batch_size is not None:
        partitions = [
            r["partition"] for r in p["cases"].values() if r["partition"] != "locked_test"
        ]
        require(
            0 < split < len(rows)
            and partitions == ["train"] * split + ["validation"] * (len(rows) - split),
            "dynamic train/validation boundary mismatch",
        )
    shared = {
        "model_name": MODEL,
        "api_base": ENDPOINT.rsplit("/chat/", 1)[0],
        "thinking_disabled": True,
        "json_output": True,
    }
    body = RunRequest(
        task_name="跨业务正文 · 开发与验证",
        artifact_type="skill",
        prompt_content=p["seed"],
        optimization_goal=p["goal"],
        optimizer={**optimizer, "skillopt_profile": "legacy"},
        grader={"kind": "json"},
        test_cases=rows,
        test_llm={**shared, "output_limit": 192},
        llm=shared,
        optimizer_seed=study.seed if study else None,
        **{k: v for k, v in limits.items() if not k.endswith("_calls")},
    )
    queued = []
    result = create_search_run(body, queued.append, isolated_sessions=factory)
    require(queued == [result.get("run_id")], "site rejected the task")
    allowed = {r["question"] for r in rows}
    runner = guarded_runner(factory, meter, "site", allowed)
    with factory() as db:
        run = db.get(Run, queued[0])
        cases = sorted(runner._load_test_cases(db, run.task_id), key=lambda c: c.id)
        require(
            [{"question": c.question, "expected_answer": c.expected_answer} for c in cases] == rows,
            "changed input order",
        )
        config = runner._load_eval_config(run.run_config, "skill")
        definitions = runner._ensure_metric_definitions(db, run, config)
        budget = study.prepare(runner) if study else TrialBudget(meter)
        clients = {
            k: LLMConfig(**shared, api_key=key, temperature=temp, max_tokens=cap)
            for k, (temp, cap) in p["settings"].items()
        }
        adapter = runner._create_adapter(run.task.project, clients["target"])
        llm = runner.llm_client_factory(clients["optimizer"], None)
        try:
            # Deliberately stop at the same boundary as LoopRunner's official search.
            # No test partition is constructed and the acceptance runner is never called.
            result = await run_skillopt(
                runner,
                db,
                run,
                body.optimizer,
                adapter,
                llm,
                runner._load_start_version(db, run),
                cases[:split],
                cases[split:],
                config,
                definitions,
                budget,
                regression={
                    "regression_threshold": 0.95,
                    "metric_tolerances": {},
                    "absolute_tolerances": {},
                },
                minimum_improvement=1e-6,
                require_usage=True,
                **adapter_options,
            )
        finally:
            await adapter.close()
            await llm.close()
        return {
            "trace": result.trace,
            "stop": run.stop_reason,
            "retained": result.selected.id if result.selected else None,
            "versions": {str(c.id): c.artifact_version.content for c in result.candidates},
            "peak_uncached_micro_cny": meter.used,
            "tokens": budget.state.tokens_used,
        }


def rescore(p, rows):
    by_q = {r["messages"][1]["content"]: r["content"] for r in rows}
    require(len(rows) == len(by_q) == 24, "incomplete batch")
    return {
        i: score(Grader(**p["grader"]), c, by_q[c["question"]])
        for i, c in p["cases"].items()
        if c["partition"] != "locked_test"
    }


async def direct(m, key):
    from skillopt.evaluation.gate import evaluate_gate

    p = m.p
    texts = [p["seed"]]
    scores = [rescore(p, m.receipts[:24])]
    steps = []
    best = 0
    stop = "round_cap"
    for n in range(1, LIMITS["max_rounds"] + 1):
        if count(scores[best], "D") == 12:
            stop = "no_development_errors"
            break
        try:
            m.begin_round()
            evidence = feedback(p, texts[0], texts[best], scores[best], steps, scores[-1])
            result = json.loads(await ask(m, key, "direct", "optimizer", p["editor"], evidence))
            draft = result["prompt"].strip()
            if draft in texts:
                stop = "unchanged"
                break
            try:
                error = protection(texts[0], draft, p["protected"][0])
            except StopSearch:
                stop = "protected_body_changed"
                break
            for c in p["cases"].values():
                if c["partition"] != "locked_test":
                    await ask(m, key, "direct", "target", draft, c["question"])
        except ResourceBudgetExhausted as exc:
            stop = "budget_exhausted:" + exc.reason
            break
        texts.append(draft)
        batch = rescore(p, m.receipts[-24:])
        scores.append(batch)
        current = count(scores[best], "V") / 12
        gate = evaluate_gate(
            draft,
            count(batch, "V") / 12,
            texts[best],
            current,
            texts[best],
            current,
            best,
            n,
            metric="hard",
        )
        steps.append(
            {
                "round": n,
                "parent": best,
                "decision": gate.action,
                "retained": gate.best_step,
                "reasoning": result.get("reasoning", ""),
                "protection_error": error,
                "vs_parent": delta(scores[best], batch),
                "vs_original": delta(scores[0], batch),
                "train": count(batch, "D"),
                "validation": count(batch, "V"),
            }
        )
        best = gate.best_step
        print("direct", n, count(batch, "D"), count(batch, "V"), gate.action, flush=True)
    return {"texts": texts, "scores": scores, "steps": steps, "retained": best, "stop": stop}


async def conduct(path, p, key, replay=None, *, continuation=None):
    m = TrialMeter(path, p, replay)
    if continuation is not None and replay is None:
        m.resume_live = p.get("prefix_size", 28)
        m.replay = continuation["receipts"][: m.resume_live]
    m.begin_search("site")
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        # Reproduce each frozen protocol, including the two historical stops.
        site = await search(
            sessionmaker(bind=engine),
            m,
            key,
            archive_adapter=replay is not None or key == "mock",
            allow_upstream_append=p.get("allow_upstream_append", False),
            protect_original_only=p.get("protect_original_only", False),
        )
    finally:
        engine.dispose()
    require(
        len(m.receipts) >= 24 and site["trace"]["selection"] == "skillopt.evaluate_gate:hard",
        "incomplete site",
    )
    site["peak_uncached_micro_cny"] = m.used - usage(m.receipts[:24])["micro_cny"]
    print(
        "site done",
        site["stop"],
        [(a["round"], a["decision"]) for a in site["trace"]["attempts"]],
        flush=True,
    )
    write(path / "site.json", site)
    m.begin_search("direct")
    baseline = await direct(m, key) if continuation is None else continuation["direct"]
    write(path / "direct.json", baseline)
    frozen = {
        "original": p["seed"],
        "direct": baseline["texts"][baseline["retained"]],
        "skillopt": site["versions"][str(site["retained"])]
        if site["retained"] is not None
        else p["seed"],
    }
    freeze = {"plan_hash": digest(p), "cutoff": len(m.receipts), "frozen": frozen}
    write(path / "freeze.json", freeze)
    if p.get("prefix_size") and frozen == continuation["frozen"]:
        # No new acceptance for previously measured identical versions.
        return {
            "plan": p,
            **freeze,
            "site": site,
            "direct": baseline,
            "receipts": m.receipts,
            "reuse_assessment": p["prior"],
            "totals": continuation["totals"],
        }
    m.frozen = frozen
    m.limit_micro_cny = min(
        p["total_cap"], m.used + p["shared_and_test"] - usage(m.receipts[:24])["micro_cny"]
    )
    tests = {t: {} for t in frozen.values()}
    versions = list(tests)
    for n, (i, c) in enumerate(
        pair for pair in p["cases"].items() if pair[1]["partition"] == "locked_test"
    ):
        for t in versions[n % len(versions) :] + versions[: n % len(versions)]:
            result = await ask(m, key, "test", "target", t, c["question"])
            tests[t][i] = score(Grader(**p["grader"]), c, result)
    arms = {k: tests[t] for k, t in frozen.items()}
    changes = {
        f"{a}->{b}": delta(arms[a], arms[b])
        for j, a in enumerate(arms)
        for b in list(arms)[j + 1 :]
    }
    passed = {}
    if continuation is not None:
        from packages.optimizers.skillopt_review import check_protected

        check_protected(p["seed"], frozen["skillopt"], p["protected"])
    for name in ("direct", "skillopt"):
        change = changes["original->" + name]
        passed[name] = bool(
            change["fixed"]
            and not (
                change["lost"]
                or change["lost_checks"]
                or (
                    not (continuation is not None and name == "skillopt")
                    and protection(p["seed"], frozen[name], p["protected"][0])
                )
            )
        )
    costs = {
        k: usage([r for r in m.receipts if r["phase"] == k])
        for k in ("shared", "site", "direct", "test")
    }
    require(
        all(costs[k]["micro_cny"] <= p["search_cap"] for k in ("site", "direct"))
        and costs["test"]["calls"] == len(versions) * 24
        and costs["shared"]["calls"] == 24
        and usage(m.receipts)["micro_cny"] == m.used <= p["total_cap"],
        "invalid spend or incomplete batch",
    )
    if continuation is not None:
        require(m.receipts[:28] == continuation["receipts"][:28], "prefix mismatch")
        costs["direct"] = continuation["costs"]["direct"]
    return {
        "plan": p,
        **freeze,
        "site": site,
        "direct": baseline,
        "acceptance": arms,
        "comparisons": changes,
        "delivery": passed,
        "totals": {k: count(v) for k, v in arms.items()},
        "costs": costs,
        "total": usage(m.receipts),
        "receipts": m.receipts,
    }


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live")
    group.add_argument("--replay", action="store_true")
    parser.add_argument("name", choices=GOALS)
    args = parser.parse_args()
    plans = {name: plan(name) for name in GOALS}
    p = plans[args.name]
    archive = ARCHIVE / f"cross-{args.name}.json"
    path = OUT / args.name
    if args.replay:
        old = load(archive)
        with tempfile.TemporaryDirectory() as tmp:
            record = asyncio.run(conduct(Path(tmp), p, "offline", old["receipts"]))
        require(digest(record) == digest(old), "replay mismatch")
    elif args.live:
        from dotenv import dotenv_values

        require(
            digest(plans) == args.live and not path.exists() and not archive.exists(),
            "plan drift or repeated run",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing credentials",
        )
        path.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(path / "plan.json", p)
        logging.disable(logging.CRITICAL)
        record = asyncio.run(conduct(path, p, key))
        write(archive, record)
    else:
        print("Both offline plans", digest(plans))
        return
    print("Complete", args.name, digest(record), record["totals"], record["costs"])


if __name__ == "__main__":
    main()
