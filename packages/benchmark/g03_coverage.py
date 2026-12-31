"""Development-only reach of the G03 intervention on the archived Pareto search."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from packages.benchmark.materials import digest, load
from packages.optimizers.reflection import PAIRING_PROTOCOL, add_contrasts, potential_matches

ROOT = Path(__file__).resolve().parents[2]
SEARCH = ROOT / "docs/checkpoints/2026-12-21/finqa-g02-search.json"


def coverage(batches, questions, schedule, parents):
    """Score actual parent batches before updating the history for each exact version."""
    history = {}
    potential = potential_matches(questions)
    rounds = []
    seen = set()
    for batch in batches:
        n, version = batch["round"], batch["candidate_id"]
        ids = batch["case_ids"]
        parent = n not in seen
        if (
            batch["partition"] != "train"
            or n < 1
            or n > len(schedule)
            or n != len(seen) + int(parent)
            or ids != schedule[n - 1]
            or (parent and version != parents[n - 1])
        ):
            raise ValueError("Unexpected partition, parent or training schedule")
        seen.add(n)
        cache = history.setdefault(version, {})
        current = []
        for ident, score in zip(ids, batch["scores"], strict=True):
            if ident not in questions or score not in (0, 1):
                raise ValueError("Expected a scored development case")
            current.append({"Inputs": questions[ident], "Feedback": {"score": score}})
            # A previously correct answer on the same question cannot serve as its control.
            cache.pop(ident, None)
        if parent and any(not score for score in batch["scores"]):
            direct = add_contrasts(current, ids)
            # Diagnostic only. Never add these extra records to real reflection prompts.
            extended = add_contrasts(current + list(cache.values()), ids + list(cache))
            rounds.append(
                {
                    "round": n,
                    "misses": len(direct),
                    "same_batch": sum(p["success_id"] is not None for p in direct),
                    "with_history": sum(p["success_id"] is not None for p in extended),
                    "any_neighbor_ignoring_scores": sum(
                        p["failure_id"] in potential for p in direct
                    ),
                }
            )
        # Include earlier proposals if the same version later becomes a parent.
        for ident, row in zip(ids, current, strict=True):
            if row["Feedback"]["score"] == 1:
                cache[ident] = row
    if len(seen) != len(schedule):
        raise ValueError("Incomplete search history")
    return {
        "reflection_rounds": len(rounds),
        "development_questions": len(questions),
        "questions_with_any_neighbor": len(potential),
        "rounds": rounds,
        **{
            key: sum(row[key] for row in rounds)
            for key in ("misses", "same_batch", "with_history", "any_neighbor_ignoring_scores")
        },
    }


def audit():
    frozen = load(SEARCH)["arms"]["D"]
    ident = frozen["run_id"]
    with closing(sqlite3.connect((ROOT / "loopforge.db").as_uri() + "?mode=ro", uri=True)) as db:
        training, excluded = db.execute(
            """SELECT json_extract(run_config, '$.dataset_split.train_ids'),
                      json_extract(run_config, '$.optimizer.training_review.excluded_positions')
               FROM runs WHERE id=? AND json_extract(run_config, '$.optimizer.selection')='pareto'""",
            (ident,),
        ).fetchone()
        omitted = set(json.loads(excluded))
        allowed = {i: k for i, k in enumerate(json.loads(training), 1) if i not in omitted}
        schedule = [[allowed[pos] for pos in batch] for batch in frozen["training_schedule"]]
        # Filter in SQL. Never select outputs, reference answers, reports or unscored partitions.
        questions = {
            k: db.execute(
                "SELECT json_extract(question, '$.question') FROM test_cases WHERE id=?", (k,)
            ).fetchone()[0]
            for k in allowed.values()
        }
        batches = [
            json.loads(row[0])
            for row in db.execute(
                """SELECT b.value FROM reports r, json_each(r.candidate_comparison, '$.search.batches') b
               WHERE r.run_id=? AND json_extract(b.value,'$.partition')='train' ORDER BY b.key""",
                (ident,),
            )
        ]
    pool = [None] + [c["id"] for c in frozen["candidates"] if c["validation_passed"] is not None]
    parents = [pool[i] for i in frozen["parents"]]
    result = coverage(batches, questions, schedule, parents)
    if (
        len(allowed) != 18
        or result["reflection_rounds"] != frozen["usage"]["optimizer"]
        or [r["round"] for r in result["rounds"]]
        != [i for i, action in enumerate(frozen["decisions"], 1) if action != "all_scores_perfect"]
    ):
        raise ValueError("Development trace does not match the archived search")
    return {
        "scope": "historical development coverage only; no model or outcome comparison",
        "source_run": ident,
        "search_sha256": digest(SEARCH.read_bytes()),
        "protocol": PAIRING_PROTOCOL,
        "external_requests": 0,
        **result,
    }


if __name__ == "__main__":
    print(json.dumps(audit(), indent=2))
