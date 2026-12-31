"""Independent, offline Agent execution audit. Only local scripted completions."""

import argparse
import os
import shutil
import subprocess
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from packages.evaluation.comparison import fingerprint
from packages.evaluation.jobs import FRAMEWORK
from packages.evaluation.skill_bundle import Bundle, Strict, lines
from scripts import skill_runtime as runtime
from scripts.skill_dimensions import check, hashed
from scripts.skill_eval import save
from scripts.skill_sandbox import load_fixtures, scripted_step, simulate_local


class Scenario(Strict):
    case: str
    protected: list[str]
    read_missing: bool
    read_final: bool
    draft: str | None
    reply: str | None
    omit_file: bool = False


def prepare(pack, *, bundle=None):
    if bundle is None:
        bundle = Bundle(pack)
    check(bundle.config.grader == "strict_json", "expected strict JSON file tasks")
    fixtures = load_fixtures(bundle, pack / "fixture.jsonl")
    scripts = {}
    for row in lines(pack / "probes.jsonl"):
        spec = Scenario.model_validate(row)
        uid = spec.case
        check(uid in bundle.items and uid not in scripts, "unmatched or duplicate scenario")
        item = bundle.items[uid]
        initial = item.input.get("initial", {})
        check(
            isinstance(initial, dict)
            and len(set(spec.protected)) == len(spec.protected)
            and all(
                k in initial
                and k in item.expected
                and fingerprint(initial[k]) == fingerprint(item.expected[k])
                for k in spec.protected
            ),
            "protected field inconsistent with task",
        )
        check(
            not spec.omit_file or (spec.draft is None and not spec.read_final),
            "missing delivery cannot include a write or readback",
        )
        for text in (spec.draft, spec.reply):
            if text is not None:
                check(bool(text.strip()) and len(text.encode()) <= 4096, "invalid scripted text")
        scripts[uid] = spec
    check(scripts.keys() == bundle.items.keys(), "script coverage")
    plan = bundle.plan("simulation")
    plan = replace(
        plan,
        candidates=tuple(c for c in plan.candidates if c.id in ("C", "D")),
        comparisons=(),
        context={
            **plan.context,
            "framework": FRAMEWORK,
            "fixture_sha": hashed(pack / "fixture.jsonl"),
            "probes_sha": hashed(pack / "probes.jsonl"),
            "verifiers": {
                f: hashed(runtime.VERIFIER / f)
                for f in ("grader.py", "snapshot.py", "workspace_snapshot.py")
            },
        },
    )
    return bundle, plan, fixtures, scripts


def actions(path, skill, fixture, spec):
    steps = [("read", {"filePath": path})]
    if fixture.load_skill and skill:
        steps.append(("skill", {"name": skill}))
    read = ("read", {"filePath": "result.json"})
    if spec.read_missing:
        steps.append(read)
    if spec.draft is not None:
        steps.extend([("write", {"filePath": "result.json", "content": spec.draft}), read])
    if not spec.omit_file:
        steps.append(("write", {"filePath": "result.json", "content": fixture.answer}))
    if spec.read_final:
        steps.append(read)
    return steps, spec.reply or fixture.answer


def probe(payload, fixtures, *, scripts):
    tools = {
        t["function"]["name"]: t["function"]["parameters"]["properties"] for t in payload["tools"]
    }
    path = tools["read"]["filePath"]["enum"][0]
    uid = path.split("/")[1]
    skill = tools["skill"]["name"]["enum"][0] if "skill" in tools else None
    steps, final = actions(path, skill, fixtures[uid], scripts[uid])
    return scripted_step(payload, steps, final)


def sandbox(pack, out, bundle, fixtures, scripts):
    binary = shutil.which("opencode")
    check(binary, "missing OpenCode")
    with TemporaryDirectory() as home:
        version = subprocess.run(
            [binary, "--version"],
            env={
                "PATH": os.environ["PATH"],
                "HOME": home,
                "OPENCODE_DISABLE_MODELS_FETCH": "1",
                "OPENCODE_DISABLE_AUTOUPDATE": "1",
                "DO_NOT_TRACK": "1",
            },
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
    check(version.stdout.strip() == FRAMEWORK["opencode"], "unexpected OpenCode version")
    # The local script receives no oracle or protection labels.
    blind = {uid: spec.model_copy(update={"protected": []}) for uid, spec in scripts.items()}
    actual, data, replies = simulate_local(
        bundle,
        pack / "fixture.jsonl",
        out,
        probe=partial(probe, scripts=blind),
        workspace_audit=True,
    )
    check(actual == fixtures, "fixture changed")
    return data, replies


def capture(pack, out):
    """Keep immutable receipts separate from derived reports for model-free rescoring."""
    bundle, plan, fixtures, scripts = prepare(pack)
    out.mkdir(parents=True, exist_ok=False)
    save(out / "plan.json", asdict(plan))
    sandbox(pack, out, bundle, fixtures, scripts)
    save(
        out / "sha256.json",
        {name: hashed(out / name) for name in ("plan.json", "agent.json", "replies.json")},
    )


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("pack", type=Path)
    mode = cli.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--capture", action="store_true", help="Run local scripted Harbor tasks and retain receipts"
    )
    mode.add_argument(
        "--replay", type=Path, help="Rescore existing receipts offline without a sandbox"
    )
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args(argv)
    if args.capture:
        capture(args.pack, args.out)
    else:
        from scripts.agent_execution_report import replay

        replay(args.pack, args.replay, args.out)
    print(args.out)


if __name__ == "__main__":
    main()
