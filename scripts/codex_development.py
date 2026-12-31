"""One Codex subscription edit on eight development cases. No selection or held-out scores."""

import argparse
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from apps.api.app.iteration_offline import Lane, request_body
from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import Binding
from packages.evaluation.iteration import measure
from packages.evaluation.skill_bundle import Bundle, encode, parse
from packages.optimizers.execution import DIRECT_EDITOR
from scripts import codex_probe as probe
from scripts.observatory_study import SETTINGS

CASES = tuple(f"d{i:02}" for i in range(1, 9))
ORDER = (
    [("original", uid) for uid in CASES] + [("edit", None)] + [("revised", uid) for uid in CASES]
)
PREFIX = probe.PREFIX
OUT = probe.ROOT / "benchmark_runs/codex-development-01"


def prepare(pack=probe.PACK):
    # Materialize only the eight authorized rows. The model never sees this directory.
    with TemporaryDirectory() as tmp, (pack / "dataset.jsonl").open() as stream:
        root = Path(tmp)
        (root / "dataset.jsonl").write_text("".join(islice(stream, len(CASES))))
        (root / "SKILL.md").write_bytes((pack / "SKILL.md").read_bytes())
        (root / "config.yaml").write_text(
            "version: 1\nbusiness: observatory\nmodel: codex-subscription\nrepeats: 1\ngrader: json\n"
        )
        bundle = Bundle(root)
    families = parse((pack / "families.json").read_text())
    if tuple(bundle.items) != CASES or any(
        families[r.family] != "train" for r in bundle.items.values()
    ):
        raise ValueError("expected d01-d08 from development only")
    return bundle


def plan(bundle):
    return {
        "scope": "development_only",
        "provider": "codex-subscription",
        "max_turns": len(ORDER),
        "cases": list(CASES),
        "manifest": bundle.manifest,
        "cli": probe.CLI,
        "goal": SETTINGS["goal"],
        "critical": SETTINGS["critical"],
        "source_sha": fingerprint(
            [Path(__file__).read_text(), Path(probe.__file__).read_text(), DIRECT_EDITOR]
        ),
    }


def execute(bundle, invoke):
    bindings = tuple(
        Binding(replace(c, partition="development"), i)
        for i, c in enumerate(bundle.plan("imported").cases, 1)
    )
    model = SimpleNamespace()
    lane = Lane(
        bundle,
        bindings,
        "skill",
        "direct",
        {**SETTINGS, "rounds": 1, "target_limit": 16, "edit_limit": 1},
        model,
    )
    original = lane.versions[0]
    records = {}

    def ask(n, prompt):
        stage, uid = ORDER[n - 1]
        identity = {"turn": n, "stage": stage, "case": uid, "prompt_sha256": probe.digest(prompt)}
        receipt = invoke(identity, prompt)
        if any(receipt[k] != v for k, v in identity.items()) or receipt["status"] != "completed":
            raise ValueError("turn mismatched or incomplete")
        records[n] = receipt
        return receipt["answer"]

    def answer_batch(body, start):
        tasks = [request_body(bundle, "skill", body, uid) for uid in CASES]
        prompts = [PREFIX + "\n".join(m["content"] for m in t["messages"]) for t in tasks]
        # Confirm the first isolated session works before dispatching the rest.
        answers = [ask(start, prompts[0])]
        with ThreadPoolExecutor(max_workers=3) as pool:
            answers.extend(pool.map(ask, range(start + 1, start + len(CASES)), prompts[1:]))
        replies = {fingerprint(t): a for t, a in zip(tasks, answers, strict=True)}
        model.answer = lambda req: replies.pop(fingerprint(req))

    answer_batch(original, 1)
    rows = lane.feedback(1, original)
    before = lane.development_scores[fingerprint(original)]
    evidence = encode(
        {
            "goal": lane.goal,
            "parent": original,
            "history": [],
            "development": [{"id": uid, **row} for uid, row in rows.items()],
        }
    )
    model.edit = lambda step, stage, messages, parent: ask(9, PREFIX + "\n".join(messages))
    reply = parse(lane.edit(1, "direct", [DIRECT_EDITOR, evidence], original))
    draft = reply["prompt"].strip()
    if not draft:
        raise ValueError("empty edit")
    answer_batch(draft, 10)
    lane.cache.clear()  # Same-text edits still require independent repeat answers.
    lane.development(draft)
    after = lane.development_scores[fingerprint(draft)]
    turns = [records[i] for i in range(1, len(ORDER) + 1)]
    if len({t["thread_sha256"] for t in turns}) != len(turns):
        raise ValueError("reused thread")
    if lane.budget.state.calls != {"target": 16, "optimizer": 1}:
        raise ValueError("unexpected call count")
    return {
        "plan": plan(bundle),
        "original": original,
        "revised": draft,
        "same_body": original == draft,
        "original_passed": sum(r.passed for r in before.values()),
        "revised_passed": sum(r.passed for r in after.values()),
        "change": measure(before, after, lane.critical),
        "fixed": [k[0] for k in before if not before[k].passed and after[k].passed],
        "harmed": [k[0] for k in before if before[k].passed and not after[k].passed],
        "batches": lane.batches,
        "usage": {
            k: sum(t["usage"][k] for t in turns)
            for k in ("input_tokens", "cached_input_tokens", "output_tokens")
        },
        "turns": turns,
    }


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def run(bundle, output):
    output.mkdir(parents=True, exist_ok=False)
    save(output / "plan.json", plan(bundle))

    def live(identity, prompt):
        path = output / f"{identity['turn']:02}.json"
        record = {**identity, "status": "started"}
        save(path, record)
        start = time.monotonic()
        try:
            thread, usage, answer = probe.answer(prompt)
            record.update(status="completed", thread_sha256=thread, usage=usage, answer=answer)
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as exc:
            record.update(status="stopped", error=type(exc).__name__)
            raise RuntimeError(
                f"Codex stopped at {identity['turn']}: {type(exc).__name__}"
            ) from None
        finally:
            record["seconds"] = round(time.monotonic() - start, 2)
            save(path, record)
        print(identity["turn"], identity["stage"], identity["case"], record["seconds"], flush=True)
        return record

    report = execute(bundle, live)
    save(output / "report.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm")
    args = parser.parse_args()
    pack = prepare()
    seal = fingerprint(plan(pack))
    if args.confirm is None:
        print("Codex subscription, 8 original + 1 direct edit + 8 revised:", seal)
    elif args.confirm != seal:
        parser.error("plan changed")
    else:
        result = run(pack, OUT)
        print(result["original_passed"], result["revised_passed"], result["usage"])
