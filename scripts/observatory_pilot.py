"""P2 Skill-only pilot. Preview by default. --offline never looks up credentials."""

import argparse
import asyncio
from dataclasses import asdict
from itertools import groupby
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api.app import models
from apps.api.app.iteration_acceptance import accept, acceptance_budget, snapshots
from apps.api.app.iteration_offline import Lane, answer_model, request_body
from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_tracks import tracked_milestones
from packages.evaluation.skill_bundle import encode, lines
from packages.experiments.runner import Limits
from packages.experiments.transport import CallLedger
from packages.optimizers import SKILLOPT_VERSION, check_skillopt
from scripts import observatory_pilot_data as data
from scripts import observatory_study as study
from scripts.iteration_offline import EXECUTION_SOURCES, FEEDBACK_PROTOCOL, bind, write
from scripts.observatory_pilot_report import compare

ZERO = Limits(0, 0)
# V1 is replay-only. V3 keeps the V2 limits, with every tracked body reserved before opening.
REPLAY = "observatory.skill.p2.v1"
FIRST_ANALYST = "edit-1-analyst"
LANE = Limits(study.LANE.requests, 1_000_000)
TOTAL = Limits(3 * LANE.requests + 384, 3_000_000)
ROUTES = {"direct": "direct", "off": "skillopt", "on": "skillopt"}
SPEC = {**study.SETTINGS, "acceptance_limit": 384}
V1_SPEC = {**SPEC, "target_limit": 180, "edit_limit": 180, "skillopt_profile": "legacy"}
OUTPUT = study.ROOT / "benchmark_runs/observatory-pilot-01"


def preview(offline=False, *, replay_v1=False):
    if replay_v1 and not offline:
        raise ValueError("v1 is offline replay only")
    check_skillopt()
    bundle, bindings = data.training()
    sources = [
        "scripts/observatory_pilot.py",
        "scripts/observatory_pilot_data.py",
        "scripts/observatory_pilot_report.py",
        "scripts/skill_gateway.py",
        "scripts/observatory_study.py",
        *EXECUTION_SOURCES,
        "packages/evaluation/graders.py",
        "packages/experiments/transport.py",
        "packages/experiments/runner.py",
    ]
    if offline:
        sources.append("scripts/observatory_pilot_mock.py")
    return {
        "schema": REPLAY if replay_v1 else "observatory.skill.p2.v3",
        "snapshot_scope": "legacy" if replay_v1 else "ordinary_best_working",
        "skillopt_training": None if replay_v1 else study.skillopt_business.preview(16),
        "offline": offline,
        "model": study.gw.MODEL,
        "endpoint": study.gw.ENDPOINT,
        "tariff": asdict(study.gw.PRICE),
        "per_lane": asdict(Limits(180, 1_000_000) if replay_v1 else LANE),
        "total": asdict(Limits(800, 3_000_000) if replay_v1 else TOTAL),
        "settings": (V1_SPEC if replay_v1 else SPEC).copy(),
        "routes": ROUTES.copy(),
        "feedback": FEEDBACK_PROTOCOL,
        "skillopt": SKILLOPT_VERSION,
        "shared": "28 seed replies, SkillOpt first round and next parent rollout",
        "training": bundle.manifest,
        "split": fingerprint([asdict(b) for b in bindings]),
        "holdout_sha": data.seal(offline),
        "old_pack_hashes": data.inputs_sha(),
        "partitions": {"development": 16, "validation": 12, "locked_test": 16},
        "runtime": fingerprint([(study.ROOT / p).read_text() for p in sources]),
    }


class Meter(CallLedger):
    """One sequential ledger. Narrow its absolute limits for each training lane."""

    def __init__(self, folder, lane=LANE, total=TOTAL):
        self.lane = lane
        self.total = total
        super().__init__(folder / "attempts.jsonl", total, study.gw.PRICE, 4096)

    def mark(self):
        return Limits(self.count, self.used)

    def spent(self, start, shared=ZERO):
        return Limits(
            self.count - start.requests + shared.requests,
            self.used - start.micro_cny + shared.micro_cny,
        )

    def begin_lane(self, shared):
        self.lane.check(shared.requests, shared.micro_cny)
        self.limits = Limits(
            min(self.total.requests, self.count + self.lane.requests - shared.requests),
            min(self.total.micro_cny, self.used + self.lane.micro_cny - shared.micro_cny),
        )
        return self.mark()

    def preflight(self, count):
        # Use at least the historic mean. Account for this run's answer lengths,
        # plus headroom for one outstanding request. reserve() enforces the hard cap.
        self.limits = self.total
        answers = set()
        costs = []
        headroom = self.tariff.cost(4096, self.max_output)
        for event in lines(self.path):
            if event.get("label", "").endswith("-answer"):
                answers.add(event["n"])
                headroom = max(headroom, event["reserved"])
            elif event["n"] in answers and event.get("cost"):
                costs.append(event["cost"])
        estimate = max(1281, (sum(costs) + len(costs) - 1) // len(costs) if costs else 0)
        self.total.check(self.count + count, self.used + count * estimate + headroom)
        return {"planned": count, "per_answer_micro": estimate, "headroom_micro": headroom}


def _ordered_history(rows, is_analyst, request_key):
    """Normalize independent first-round analysts only. Keep the raw receipts intact."""
    ordered = []
    for parallel, batch in groupby(rows, is_analyst):
        group = list(batch)
        if parallel:
            group.sort(key=request_key)
        ordered.extend(group)
    return ordered


class PilotTransport(study.Transport):
    """No prefetch. One request at a time, including all retries. Never cache acceptance."""

    # This historical protocol consumes an ordered shared prefix.
    parallel_analysts = False

    def __init__(self, folder, provider, meter, name, seed=None, prefix=None, *, parallel=False):
        self.ledger = meter
        self.provider = provider
        self.name = name
        self.answers = folder / (name + "-answers.jsonl")
        self.shared = seed or {}
        self.prefix = prefix
        self.parallel = parallel
        self._remaining = list(prefix) if name == "on" and prefix is not None else []
        self.index = 0

    def answer(self, request):
        key = fingerprint(request)
        if key in self.shared:
            return self.shared[key]
        return self.dispatch("answer", study.wire(request))

    def dispatch(self, job, payload):
        key = fingerprint([job, payload])
        if self.parallel:
            key = (job, key)
        if self.prefix is not None and self.name == "on":
            # Official analysts may arrive in any order within this block. Consume
            # one occurrence per request, never crossing a merge or other serial call.
            for i, (expected, reply) in enumerate(self._remaining):
                if key == expected:
                    self._remaining.pop(i)
                    self.index += 1
                    return reply
                if not self.parallel or job != FIRST_ANALYST or expected[0] != FIRST_ANALYST:
                    break
            raise ValueError("first-round request mismatch")
        reply = super().dispatch(self.name + "-" + job, payload)
        if self.prefix is not None:
            self.prefix.append((key, reply))
        return reply


class PilotLane(Lane):
    def feedback(self, step, parent, ids=None):
        rows = super().feedback(step, parent, ids)
        if self.model.name == "off":
            for row in rows.values():
                row.pop("development_progress", None)
            self.sources[step][1]["feedback_sha"] = fingerprint([self.goal, rows])
        if step == 2 and self.engine == "skillopt":
            # All first-round edits, native gate, and the selected parent's actual
            # answers must be identical before allowing any independent edits.
            prefix = self.model.prefix
            edits = self.edits
            if self.model.parallel:
                edits = _ordered_history(
                    edits,
                    lambda e: e["round"] == 1 and e["stage"] == "analyst",
                    lambda e: e["request_sha"],
                )
                prefix = _ordered_history(
                    prefix, lambda pair: pair[0][0] == FIRST_ANALYST, lambda pair: pair[0]
                )
            digest = fingerprint([self.steps[0], self.events, edits, self.batches, parent, prefix])
            if self.model.name == "off":
                self.prefix_digest = digest
                self.prefix_end = self.model.ledger.mark()
            elif self.model.index != len(prefix) or self.prefix_digest != digest:
                raise ValueError("first-round history mismatch")
            self.model.prefix = None
        return rows

    def check_messages(self, messages):
        raw = encode(messages)
        if any(self.bundle.items[i].input["观测参数"] in raw for i in self.valid):
            raise ValueError("validation leakage")


def train(folder, provider, meter, bundle, bindings, spec):
    origin = bundle.skill.split("\n---\n", 1)[1].strip()
    seed = {}
    model = PilotTransport(folder, provider, meter, "seed")
    meter.begin_lane(ZERO)
    api = answer_model(bundle, spec)
    for uid in bundle.items:
        payload = request_body(bundle, "skill", origin, uid, api=api)
        seed[fingerprint(payload)] = model.answer(payload)
    if len(seed) != 28:
        raise ValueError("incomplete common answers")
    write(folder / "shared.json", seed)
    common = meter.mark()
    prefix = []
    shared = common
    runs = {}
    for arm, engine in ROUTES.items():
        start = meter.begin_lane(shared)
        model = PilotTransport(
            folder,
            provider,
            meter,
            arm,
            seed,
            prefix if arm != "direct" else None,
            parallel=engine == "skillopt"
            and spec["skillopt_profile"] == study.skillopt_business.PROFILE,
        )
        lane = PilotLane(bundle, bindings, "skill", engine, spec, model)
        if arm == "on":
            lane.prefix_digest = runs["off"]["prefix_sha"]
        result = asyncio.run(lane.search())
        third = result["steps"][2]
        result["milestones"]["third"] = third.get("incumbent", third["retained"])
        if spec["skillopt_profile"] != "legacy":
            result["milestones"].update(tracked_milestones(result))
        result["meter"] = {
            "including_shared": asdict(meter.spent(start, shared)),
            "exclusive": asdict(meter.spent(start)),
        }
        result["send_changes"] = arm != "off"
        if arm != "direct":
            result["prefix_sha"] = lane.prefix_digest
        if arm == "off":
            end = lane.prefix_end
            shared = Limits(
                common.requests + end.requests - start.requests,
                common.micro_cny + end.micro_cny - start.micro_cny,
            )
        write(folder / (arm + ".json"), result)
        runs[arm] = result
    write(folder / "training.json", runs)
    freeze = {
        "plan_sha": fingerprint(study.read(folder / "plan.json")),
        "training_sha": fingerprint(runs),
        "snapshots": snapshots(runs)[1],
        "seed": asdict(common),
        "through_first": asdict(shared),
        "prefix_calls": len(prefix),
        "meter": asdict(meter.mark()),
    }
    write(folder / "frozen.json", freeze)
    return runs, freeze


def evaluate(folder, plan, provider, meter, bundle, runs, freeze):
    if (
        fingerprint(plan)
        != fingerprint(preview(plan["offline"], replay_v1=plan["schema"] == REPLAY))
        or study.read(folder / "plan.json") != plan
        or freeze["plan_sha"] != fingerprint(plan)
        or study.read(folder / "frozen.json") != freeze
        or freeze["training_sha"] != fingerprint(runs)
        or study.read(folder / "training.json") != runs
        or snapshots(runs)[1] != freeze["snapshots"]
        or freeze["meter"] != asdict(meter.mark())
    ):
        raise ValueError("invalid freeze")
    spec = plan["settings"]
    if plan["snapshot_scope"] == "ordinary_best_working":
        for run in runs.values():
            aliases = tracked_milestones(run)
            if "round_versions" not in run or not aliases.items() <= run["milestones"].items():
                raise ValueError("incomplete frozen round versions")
    budget, count = acceptance_budget({"skill": runs}, spec, 16)
    forecast = meter.preflight(count)
    write(folder / "opened.json", {"frozen_sha": fingerprint(freeze), **forecast})
    panel, groups = data.open_panel(bundle, plan["offline"], plan["holdout_sha"])
    families = {
        k: v for k, v in study.read(study.PACK / "families.json").items() if v != "locked_test"
    }
    families.update(dict.fromkeys(groups, "locked_test"))
    engine = create_engine("sqlite://")
    models.Base.metadata.create_all(engine)
    with Session(engine) as db:
        project, bound = bind(db, panel, {**spec, "families": families})
        source, bindings = bound["skill"]
        locked = [b.case.case for b in bindings if b.partition == "locked_test"]
        transport = PilotTransport(folder, provider, meter, "test")
        result = accept(
            db, project, source.id, "skill", panel, locked, runs, spec, transport, budget
        )
        if len(result["trials"]) != count or budget.state.calls != {"target": count}:
            raise ValueError("incomplete acceptance")
        db.commit()
    write(folder / "acceptance.json", result)
    report = compare(runs, result, spec["critical"])
    report["acceptance_meter"] = asdict(meter.spent(Limits(**freeze["meter"])))
    return report


def run(folder, plan, provider):
    if plan != preview(plan["offline"], replay_v1=plan["schema"] == REPLAY) or plan[
        "offline"
    ] == isinstance(provider, study.Provider):
        raise ValueError("wrong mode or plan")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    write(folder / "plan.json", plan)
    meter = Meter(folder, Limits(**plan["per_lane"]), Limits(**plan["total"]))
    try:
        if not plan["offline"]:
            provider.require_available()
        bundle, bindings = data.training()
        if (
            bundle.manifest != plan["training"]
            or fingerprint([asdict(b) for b in bindings]) != plan["split"]
        ):
            raise ValueError("unconfirmed training data")
        runs, freeze = train(folder, provider, meter, bundle, bindings, plan["settings"])
        report = evaluate(folder, plan, provider, meter, bundle, runs, freeze)
        report.update(
            offline=plan["offline"],
            meter=asdict(meter.mark()),
            unsettled=len(meter.pending),
            frozen_sha=fingerprint(freeze),
        )
        write(folder / "report.json", report)
        return report
    finally:
        write(
            folder / "meter.json",
            {
                "count": meter.count,
                "reserved_or_spent_micro": meter.used,
                "unsettled": len(meter.pending),
                "offline": plan["offline"],
            },
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", type=Path, metavar="NEW_FOLDER")
    mode.add_argument("--confirm", metavar="PLAN_SHA")
    parser.add_argument(
        "--replay-v1", action="store_true", help="use with --offline for archived v1 fixtures"
    )
    args = parser.parse_args()
    plan = preview(args.offline is not None, replay_v1=args.replay_v1)
    seal = fingerprint(plan)
    if args.offline:
        from scripts.observatory_pilot_mock import scripted

        result = run(args.offline, plan, scripted)
        print(
            encode(
                {
                    "offline": True,
                    "external_calls": 0,
                    "simulated": result["meter"],
                    "feedback_observed": result["feedback_observed"],
                }
            )
        )
    elif args.confirm is None:
        print(encode({"plan": plan, "seal": seal}))
    else:
        if args.confirm != seal:
            raise ValueError("changed pilot plan")
        provider = study.Provider(OUTPUT, study.credential())
        try:
            run(OUTPUT, plan, provider)
        finally:
            provider.client.close()


if __name__ == "__main__":
    main()
