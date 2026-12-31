"""Run the pinned SkillOpt trainer with Codex subscription turns. Preview by default."""

import argparse
import asyncio
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from apps.api.app.iteration_offline import Lane
from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import Binding
from packages.evaluation.skill_bundle import Bundle, encode
from packages.optimizers import skillopt_business
from scripts import codex_development as dev
from scripts import codex_probe as probe
from scripts import observatory_pilot_data as data
from scripts.iteration_offline import EXECUTION_SOURCES, write
from scripts.observatory_study import SETTINGS

LIMIT = 320
OUT = probe.ROOT / "benchmark_runs/codex-skillopt-01"
MODEL = "codex-subscription"
SPEC = {k: SETTINGS[k] for k in ("goal", "critical", "rounds", "skillopt_profile")}
SPEC.update(
    seed=skillopt_business.preview(16)["recipe"]["seed"], target_limit=LIMIT, edit_limit=LIMIT
)


def prepare():
    # training() reads exactly the 16 development and 12 validation records.
    original, split = data.training()
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "SKILL.md").write_text(original.skill)
        (root / "config.yaml").write_text(
            f"version: 1\nbusiness: observatory\nmodel: {MODEL}\nrepeats: 1\ngrader: json\n"
        )
        (root / "dataset.jsonl").write_text(
            "".join(encode(i.model_dump()) + "\n" for i in original.items.values())
        )
        bundle = Bundle(root)
    bindings = []
    for case, old in zip(bundle.plan("imported").cases, split, strict=True):
        if case.case != old.case.case or case.family != old.case.family:
            raise ValueError("split mismatch")
        bindings.append(Binding(replace(case, partition=old.case.partition), old.db_id))
    groups = {
        p: [b.case.case for b in bindings if b.partition == p] for p in ("train", "validation")
    }
    if len(groups["train"]) != 16 or len(groups["validation"]) != 12:
        raise ValueError("unexpected training split")
    sources = (
        *EXECUTION_SOURCES,
        "scripts/codex_skillopt.py",
        "scripts/codex_probe.py",
        "scripts/codex_development.py",
        "scripts/observatory_pilot_data.py",
        "packages/evaluation/graders.py",
    )
    plan = {
        "model": MODEL,
        "cli": probe.CLI,
        "limit": LIMIT,
        "engine": "skillopt",
        "profile": skillopt_business.preview(16),
        "settings": SPEC,
        "manifest": bundle.manifest,
        "partitions": groups,
        "split": fingerprint([asdict(b) for b in bindings]),
        "runtime": fingerprint([(probe.ROOT / f).read_text() for f in sources]),
    }
    return bundle, tuple(bindings), plan


class Subscription:
    """Reserve every CLI call before dispatch. One ledger for answers and optimizer calls."""

    # This archived subscription protocol predates per-call token metadata.
    # Its replay compares complete epoch-transition records, including their keys.
    record_output_limits = False

    def __init__(self, folder, pool, invoke):
        self.folder, self.pool, self.invoke = folder, pool, invoke
        self.pending = {}
        self.threads = set()
        self.count = 0
        self.usage = Counter()

    def _call(self, n, stage, parts):
        if len(parts) != 2 or not all(isinstance(s, str) for s in parts):
            raise ValueError("expected a system/user pair")
        prompt = dev.PREFIX + "\n".join(parts)
        if any(x in prompt for x in ("/Users/", "/private/tmp/", "/private/var/", "/var/folders/")):
            raise ValueError("local path in message")
        ticket = {"n": n, "stage": stage, "prompt_sha256": probe.digest(prompt)}
        path = self.folder / f"{n:03}.json"
        write(path, {**ticket, "status": "started"})
        start = time.monotonic()
        thread, usage, answer = self.invoke(n, stage, parts, prompt)
        row = {
            **ticket,
            "status": "completed",
            "thread_sha256": thread,
            "usage": usage,
            "answer": answer,
            "seconds": round(time.monotonic() - start, 2),
        }
        dev.save(path, row)
        return row

    def dispatch(self, stage, messages):
        if not messages or self.count + len(messages) > LIMIT or self.pending:
            raise ValueError("empty, outstanding or over-budget batch")
        start = self.count + 1
        self.count += len(messages)
        print(f"{start}-{self.count} {stage}", flush=True)
        jobs = [(i, stage, parts) for i, parts in enumerate(messages, start)]
        rows = []
        if start == 1:
            rows.append(self._call(*jobs.pop(0)))
        rows.extend(self.pool.map(lambda job: self._call(*job), jobs))
        for row in rows:
            t = row["thread_sha256"]
            if not t or t in self.threads or not row["answer"].strip():
                raise ValueError("invalid or duplicate turn")
            self.threads.add(t)
            self.usage.update(row["usage"])
        return [r["answer"] for r in rows]

    def answer(self, request):
        return self.pending.pop(fingerprint(request))

    fresh_answer = answer

    def edit(self, step, stage, messages, parent):
        return self.dispatch(f"edit-{step}-{stage}", [messages])[0]


class CodexLane(Lane):
    """Parallelize a requested rollout only. The official trainer owns every decision."""

    def batch(self, content, partition, ids=None, *, fresh=False):
        allowed = {"development": self.train, "validation": self.valid}[partition]
        selected = allowed if ids is None else list(ids)
        if len(set(selected)) != len(selected) or not set(selected) <= set(allowed):
            raise ValueError("unapproved batch")
        requests = [self.request(content, i) for i in selected]
        # Matches Lane.batch. Every explicit resample receives a new session.
        resample = fresh or (
            partition == "development" and any(fingerprint(r) in self.cache for r in requests)
        )
        missing = {
            fingerprint(r): r for r in requests if resample or fingerprint(r) not in self.cache
        }
        if missing:
            self.budget.require_batch(targets=len(missing))
            messages = [[m["content"] for m in req["messages"]] for req in missing.values()]
            answers = self.model.dispatch(partition, messages)
            self.model.pending = dict(zip(missing, answers, strict=True))
        result = super().batch(
            content, partition, selected if ids is not None else None, fresh=fresh
        )
        if self.model.pending:
            raise ValueError("unconsumed answers")
        return result

    def feedback(self, step, parent, ids=None):
        rows = super().feedback(step, parent, ids)
        # Keep the project's progress diagnostics local, as in the unenhanced control.
        for row in rows.values():
            row.pop("development_progress", None)
        self.sources[step][1]["feedback_sha"] = fingerprint([self.goal, rows])
        return rows

    def check_messages(self, messages):
        raw = encode(messages)
        if any(self.bundle.items[i].input["观测参数"] in raw for i in self.valid):
            raise ValueError("validation leakage")


def simulate(n, stage, parts, prompt):
    from scripts.observatory_pilot_mock import scripted

    reply = scripted(
        {"messages": [{"content": m} for m in parts], "temperature": int(stage.startswith("edit-"))}
    )
    return f"mock-{n}", {}, reply["choices"][0]["message"]["content"]


def live(n, stage, parts, prompt):
    return probe.answer(prompt)


def execute(folder, seal, *, offline):
    bundle, bindings, plan = prepare()
    if fingerprint(plan) != seal or plan["profile"]["profile"] != "official_defaults":
        raise ValueError("unconfirmed plan")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    write(folder / "plan.json", {"offline": offline, "plan": plan, "seal": seal})
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        model = Subscription(folder, pool, simulate if offline else live)
        lane = CodexLane(bundle, bindings, "skill", "skillopt", SPEC, model)
        lane.goal = SPEC["goal"]
        result = asyncio.run(lane.search())
    if (
        sum(result["calls"].values()) != model.count
        or len(model.threads) != model.count
        or any(result["native"][k] != v for k, v in plan["profile"].items())
        or result["reused"]
        or result["engine"] != "skillopt"
    ):
        raise ValueError("incomplete or inconsistent training evidence")
    write(folder / "training.json", result)
    best = result["versions"][str(result["milestones"]["final"])]
    meta = bundle.skill.split("\n---\n", 1)[0]
    (folder / "SKILL.md").write_text(meta + "\n---\n" + best + "\n")
    freeze = {
        "offline": offline,
        "plan_sha": seal,
        "training_sha": fingerprint(result),
        "body_sha": fingerprint(best),
        "best": result["native"]["best_origin"],
        "current": result["native"]["current_origin"],
        "sessions": model.count,
        "usage": dict(model.usage),
        "seconds": round(time.monotonic() - start, 2),
    }
    write(folder / "frozen.json", freeze)
    return freeze


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", type=Path)
    mode.add_argument("--confirm")
    args = parser.parse_args()
    if args.confirm:
        print(execute(OUT, args.confirm, offline=False))
    else:
        seal = fingerprint(prepare()[2])
        if args.offline:
            print(execute(args.offline, seal, offline=True))
        else:
            print("Preview only. Official SkillOpt, up to 320 subscription sessions.", seal)
