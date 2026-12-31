"""Controlled SkillOpt comparisons. The self-check never reads keys or uses a network."""

import argparse
import asyncio
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import appendix_study as joint
from packages.benchmark.materials import canonical
from packages.benchmark.skillopt_refund import require, write
from packages.benchmark.skillopt_version_review import measurements

REWRITE = "rewrite_from_suggestions"
PATCH = "patch"


class Meter(joint.Meter):
    async def send(self, arm, role, allowed, request, send):
        i = len(self.rows)
        result = await super().send(arm, role, allowed, request, send)
        if role == "optimizer":
            user = json.loads(request.content)["messages"][1]["content"]
            self.rows[i]["repeat_input"] = '"repeated_development":' in user
            self.rows[i]["history_input"] = '"earlier_development":' in user
        return result

    def simulate(self, request, idx):
        if self.leader and len(self.rows) - 1 < self.leader.prefix:
            return super().simulate(request, idx)
        system, user = [m["content"] for m in json.loads(request.content)["messages"]]
        # Exercise a relapse on an already seen item and a noisy repeated draw.
        if idx and (
            (idx == "D02" and "新版2" in system and "新版3" not in system)
            or (getattr(self, "observation", None) == "repeat_candidate" and self.round == 3)
        ):
            return joint.base.prior.print_probe.response(
                request,
                {
                    "model": joint.base.site.MODEL,
                    "input": 100,
                    "output": 50,
                    "cached": 0,
                    "content": "{}",
                },
            )
        if idx or "update-size controller" in system or "0-based indices" in user:
            return super().simulate(request, idx)
        if self.editor == PATCH:
            items = {"edits": [{"op": "append", "content": f"新版{self.round}-{len(user)}"}]}
            body = {"patch": items} if "Trajectories" in user else items
            return joint.base.prior.print_probe.response(
                request,
                {
                    "model": joint.base.site.MODEL,
                    "input": 100,
                    "output": 50,
                    "cached": 0,
                    "content": canonical(body),
                },
            )
        return super().simulate(request, idx)


@dataclass(frozen=True)
class Comparison:
    stage: str
    editor: str = REWRITE
    VERSIONS = ("control", "change")

    def __post_init__(self):
        if self.stage not in ("v1", "v2", "v3") or self.editor not in (PATCH, REWRITE):
            raise ValueError("unknown comparison")
        if self.stage == "v1" and self.editor != REWRITE:
            raise ValueError("V1 compares both modes")

    @property
    def modes(self):
        return {"control": self.editor, "change": PATCH if self.stage == "v1" else self.editor}

    def options(self, v):
        return {
            "update_mode": self.modes[v],
            "gate_appendix": True,
            "repeat_mode": "feedback"
            if self.stage == "v3" or (self.stage == "v2" and v == "change")
            else "diagnostic",
            "history": self.stage == "v3" and v == "change",
        }

    def meter(self, *args, **kw):
        meter = Meter(*args, **kw)
        meter.editor = self.modes.get(meter.version)
        return meter

    def plan(self):
        spec = joint.plan()
        spec.update(
            tasks={n: joint.task(n, variant=int(self.stage[-1])) for n in spec["tasks"]},
            arms={v: self.options(v) for v in self.VERSIONS},
            train=dict.fromkeys(self.VERSIONS, 64),
            mode=self.stage,
            editor=self.modes,
            comparison={
                "v1": "official rewrite vs patch",
                "v2": "measured vs measured and fed back",
                "v3": "current vs current and prior development probes",
            }[self.stage],
        )
        return spec

    def assess(self, record):
        for group in record["results"].values():
            for v in self.VERSIONS:
                joint.validate_trace(group[v], "on")
        report = joint.review.assess(record, experiment=self)
        report["measurements"] = measurements(record, self)
        return report

    async def execute(self, root, *, key=None):
        spec = self.plan()
        await joint.execute(root, spec, key, comparison=self)
        record = joint.review.base.collect(root, self.VERSIONS)
        report = self.assess(record)
        report["mode"] = "live" if key else "mock"
        write(root / "summary.json", report)
        return report


def self_check_counts(result, experiment):
    """Assert the deliberately exercised branches. Never apply mock expectations to live runs."""
    require(result["mode"] == "mock", "unexpected model access")
    paths = result["measurements"]["paths"]
    repeat = result["measurements"]["repeat"]
    require(repeat and repeat["epochs"] == 3 and len(repeat["samples"]) == 128, "repeat coverage")
    require(any(x["varying"] for x in repeat["samples"].values()), "noise not detected")
    require(len(paths) == 4, "missing mock paths")
    for task in ("rental", "airing"):
        for arm in experiment.VERSIONS:
            data = paths[f"{task}/{arm}"]
            options = experiment.options(arm)
            steps = result["businesses"][task]["arms"][arm]["training"]
            require([s["round"] for s in steps] == [1, 2, 3, 4], "incomplete mock path")
            expected = [2, 3, 4] if options["repeat_mode"] == "feedback" else []
            require(data["repeat_feedback_steps"] == expected, "missing or unexpected feedback")
            require(
                data["history_feedback_steps"] == ([2, 3, 4] if options["history"] else [])
                and bool(data["calls"].get("history")) == options["history"],
                "missing or unexpected history",
            )
            if options["history"]:
                require(
                    set(data["history_draws"]) == {"recurred", "repaired", "stable"},
                    "incomplete history fixture",
                )
    return {
        "stage": experiment.stage,
        "editors": experiment.modes,
        "rounds_per_path": 4,
        "logical_simulated_calls": result["total"]["logical"],
        "inspect_ai": repeat["inspect_ai"],
        "repeat_sides": len(repeat["samples"]),
        "observations_per_side": repeat["epochs"],
        "paths": paths,
    }


async def self_check(root, stage, editor):
    experiment = Comparison(stage, editor)
    with patch.object(httpx.AsyncHTTPTransport, "handle_async_request", joint.prior.replay.deny):
        result = await experiment.execute(root)
    write(root / "self-check.json", self_check_counts(result, experiment))
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--stage", choices=["v1", "v2", "v3"], required=True)
    cli.add_argument("--editor", choices=[REWRITE, PATCH], default=REWRITE)
    cli.add_argument("--out", type=Path)
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        result = asyncio.run(
            self_check(args.out or Path(tmp) / args.stage, args.stage, args.editor)
        )
        print(
            args.stage,
            args.editor,
            "mock complete",
            result["total"]["logical"],
            "simulated calls; no API",
        )
