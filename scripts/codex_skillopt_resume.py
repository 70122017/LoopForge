"""Continue the exact interrupted subscription plan; never send a completed input again."""

import argparse
import subprocess
from pathlib import Path
from threading import Lock

from scripts import codex_skillopt as study
from scripts.codex_skillopt_review import read, turns

ROOT = study.OUT
ATTEMPTS = ROOT / "continuation"
SEAL = "b985bfc104e2da10a2030c896c1a1c40f4953d48e225fe0b6ca983ecde987fd4"


class ReplayedPrefix(Exception):
    pass


class Recovery:
    def __init__(self, live=False):
        plan = read(ROOT / "plan.json")
        if (
            plan["offline"]
            or plan["seal"] != SEAL
            or study.fingerprint(plan["plan"]) != SEAL
            or (ROOT / "frozen.json").exists()
        ):
            raise ValueError("not the interrupted plan")
        # Keep the original reservation log and every continuation in one budget.
        history = [ROOT, ROOT / "resumed", *sorted(ROOT.glob("resume-*"))]
        if not history[1].is_dir() or any(
            (p / "frozen.json").exists() or read(p / "plan.json") != plan for p in history
        ):
            raise ValueError("completed run or changed plan")
        self.dest = ROOT / f"resume-{len(history):03}"
        self.rows = turns(history[-1])
        attempts = turns(ATTEMPTS)
        original = turns(ROOT)
        if [r["n"] for r in self.rows] != list(range(1, len(self.rows) + 1)) or [
            r["attempt"] for r in attempts
        ] != list(range(len(original) + 1, len(original) + 1 + len(attempts))):
            raise ValueError("non-contiguous prefix or reservation ledger")
        completed = [r for r in original + attempts if r["status"] == "completed"]
        ids = {r["thread_sha256"] for r in self.rows if r["status"] == "completed"}
        if len(ids) != len(completed) or ids != {r["thread_sha256"] for r in completed}:
            raise ValueError("missing or duplicated completed requests")
        self.remaining = {r["n"]: r for r in self.rows}
        self.lock = Lock()
        self.live = live
        self.count = len(original) + len(attempts)

    def __call__(self, n, stage, parts, prompt):
        digest = study.probe.digest(prompt)
        with self.lock:
            if n <= len(self.rows):
                # Analysts in the same official parallel block can arrive in either order.
                matches = [
                    i
                    for i, r in self.remaining.items()
                    if r["stage"] == stage
                    and r["prompt_sha256"] == digest
                    and (n == i or stage.endswith("-analyst"))
                ]
                if not matches:
                    raise ValueError("replayed input changed")
                r = self.remaining.pop(matches[0])
                if r["status"] == "completed":
                    return r["thread_sha256"], r["usage"], r["answer"]
                if not self.live:
                    return f"missing-{n}", {}, "{}"
            elif self.remaining:
                raise ValueError("missing part of prefix")
            elif not self.live:
                raise ReplayedPrefix
        for attempt in range(3):
            with self.lock:
                if self.count >= study.LIMIT:
                    raise ValueError("subscription limit reached")
                self.count += 1
                path = ATTEMPTS / f"{self.count:03}.json"
                ticket = {"attempt": self.count, "n": n, "stage": stage, "prompt_sha256": digest}
                study.write(path, {**ticket, "status": "started"})
            try:
                thread, usage, answer = study.probe.answer(prompt)
            except (subprocess.SubprocessError, ValueError) as exc:
                study.dev.save(
                    path, {**ticket, "status": "no_receipt", "error": type(exc).__name__}
                )
                if attempt == 2 or (isinstance(exc, ValueError) and str(exc) != "unexpected event"):
                    raise
                continue
            study.dev.save(path, {**ticket, "status": "completed", "thread_sha256": thread})
            return thread, usage, answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", type=Path)
    mode.add_argument("--confirm")
    args = parser.parse_args()
    if args.confirm and args.confirm != SEAL:
        raise ValueError("unconfirmed plan")
    live = args.preflight is None
    provider = Recovery(live)
    # Keep the exact sealed lane and upstream trainer. Only bind the replay transport here.
    if live:
        study.live = provider
    else:
        study.simulate = provider
    try:
        result = study.execute(provider.dest if live else args.preflight, SEAL, offline=not live)
    except ReplayedPrefix:
        if live or provider.remaining:
            raise
        print(
            "Verified prefix",
            len(provider.rows),
            "prior attempts",
            provider.count,
            "No new sessions.",
        )
        return
    print(result, "attempts including interrupted sessions", provider.count)


if __name__ == "__main__":
    main()
