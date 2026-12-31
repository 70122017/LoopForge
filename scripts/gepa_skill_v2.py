"""V2: replay frozen diagnostics and exercise GEPA using only scripted local calls."""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from packages.evaluation.branch_review import comparable_pairs, contrast, lineage, panel
from packages.evaluation.comparison import fingerprint
from packages.evaluation.graders import Grader
from packages.optimizers.gepa_skill import run_offline
from scripts.gepa_skill_v1 import AREA, BIN, SKILL, answer, examples

# Two different fixes, then a deliberately faulty combination, then a repair and a tie.
FAULT = "Exception: leave bin 5 unchanged."
BOTH = SKILL + "\n" + AREA + "\n" + BIN
EDITS = [
    SKILL + "\n" + AREA,
    SKILL + "\n" + BIN,
    BOTH + "\n" + FAULT,
    BOTH + "\n" + FAULT,
    BOTH,
    BOTH + "\n" + FAULT,
]


def scripted_answer(body, question):
    if FAULT in body and question.endswith(":5"):
        body = body.replace(BIN, "")
    return answer(body, question)


class Interrupted(Exception):
    pass


class LocalTrace:
    """Offline fault harness. Only a matching, contiguous prefix can substitute for calls."""

    def __init__(self, prefix=(), interrupt=None):
        self.prefix = prefix
        self.interrupt = interrupt
        self.rows = []
        self.edits = 0

    def call(self, role, *args):
        index = len(self.rows)
        signature = fingerprint([index, role, args])
        if role == "rewrite":
            self.edits += 1
        if index < len(self.prefix):
            row = self.prefix[index]
            if row["request"] != signature or row["response_sha"] != fingerprint(row["response"]):
                raise ValueError("prefix mismatch")
        else:
            if self.interrupt == index:
                raise Interrupted
            response = EDITS[self.edits - 1] if role == "rewrite" else scripted_answer(*args)
            row = {
                "request": signature,
                "response_sha": fingerprint(response),
                "response": response,
            }
        self.rows.append(row)
        return row["response"]

    def run(self):
        result = run_offline(
            business="warehouse",
            skill=SKILL,
            examples=examples(),
            grader=Grader(kind="json"),
            answer=lambda *args: self.call("answer", *args),
            rewrite=lambda prompt: self.call("rewrite", prompt),
            width=2,
            rounds=3,
            max_targets=68,
            max_rewrites=6,
        )
        if len(self.rows) < len(self.prefix):
            raise ValueError("unused prefix")
        return result


def controlled():
    clean = LocalTrace()
    result = clean.run()
    interrupted = LocalTrace(interrupt=15)
    try:
        interrupted.run()
    except Interrupted:
        pass
    else:
        raise ValueError("partial result returned")
    # Start GEPA afresh and replay in order, including both same-prompt rewrites.
    resumed = LocalTrace(json.loads(json.dumps(interrupted.rows)))
    restored = resumed.run()
    if clean.rows != resumed.rows or restored.report() != result.report():
        raise ValueError("prefix replay differs from uninterrupted control")
    observations = {}
    rounds = []
    for r in result.rounds:
        scores = panel(r.development)
        if r.parent in observations:
            for key, row in scores[r.parent].items():
                previous = observations[r.parent][key]
                if (row.passed, row.fields) != (previous.passed, previous.fields):
                    raise ValueError("scripted parent changed")
        observations.update(scores)
        evidence = {
            c.id: {
                "parent": r.parent,
                "method": "gepa",
                "batch": fingerprint([case.input_sha for case in r.development.plan.cases]),
                "feedback": prompt,
                "grader": r.development.plan.cases[0].grader,
                "body": c.bodies["warehouse"],
            }
            for c, prompt in zip(r.development.plan.candidates[1:], r.prompts, strict=True)
        }
        (pair,) = comparable_pairs(evidence)
        rounds.append(
            {
                "parent": r.parent,
                "decisions": r.decisions,
                "provenance": pair,
                "evidence": evidence,
                "development": r.development.summary(),
                "contrast": contrast(scores, r.parent, r.proposals) if pair["eligible"] else None,
            }
        )

    def path_to(last):
        path = []
        while last is not None:
            path.append(last)
            last = result.drafts[last].parent
        return lineage(observations, path[::-1])

    return {
        "source": "scripted_offline",
        "gepa": result.report()["gepa"],
        "rounds": rounds,
        "path_to_last_proposal": path_to(result.rounds[-1].proposals[0]),
        "path_to_official_best": path_to(result.best_id),
        "pool": result.pool,
        "best_id": result.best_id,
        "calls": result.calls,
        "validation": result.validation.summary(),
        "recovery": {
            "prefix_successes": len(interrupted.rows),
            "injected_failures": 1,
            "new_successes": len(resumed.rows) - len(interrupted.rows),
            "same_as_clean_run": True,
            "result_sha": fingerprint(result.report()),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        from packages.benchmark.gepa_skill_replay import historical

        report = {
            "historical": historical(),
            "simulation": controlled(),
            "new_api_calls": 0,
            "new_micro_cny": 0,
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        stream.write("\n")
    print(
        json.dumps(
            {
                "archived": report["historical"]["usage"],
                "simulated": report["simulation"]["calls"],
                "new_api_calls": 0,
            }
        )
    )


if __name__ == "__main__":
    main()
