"""Audit archived SkillOpt subscription training without invoking Codex or opening tests."""

from collections import Counter

from apps.api.app.iteration_offline import answer_model, request_body, verify_trace
from packages.evaluation.comparison import TrialKey, fingerprint, score_text
from packages.evaluation.iteration_report import paired_delta
from packages.evaluation.skill_bundle import parse
from scripts import codex_skillopt as study

ARCHIVE = study.probe.ROOT / "docs/checkpoints/2026-12-30/codex-skillopt-01"
# Replay only. New dispatches still require the current executable's exact seal.
ARCHIVE_PLAN = "b985bfc104e2da10a2030c896c1a1c40f4953d48e225fe0b6ca983ecde987fd4"
ARCHIVE_TRAINING = "5ef1dcc35dadda398d903604647534c8030f7487d8f68ff25ab8fe3a9e76cb36"


def read(path):
    return parse(path.read_text())


def turns(folder):
    return [read(p) for p in sorted(folder.glob("[0-9]*.json"))]


def attempts(folder):
    """Charge the initial requests and all continuations, never local replay."""
    tickets = []
    for r in turns(folder):
        ticket = {k: r[k] for k in ("n", "stage", "prompt_sha256", "status")}
        ticket["attempt"] = r["n"]
        if r["status"] == "completed":
            ticket["thread_sha256"] = r["thread_sha256"]
        else:
            ticket["status"] = "no_receipt"
        tickets.append(ticket)
    return tickets + turns(folder / "continuation")


def check_attempts(tickets, records):
    if len(tickets) > study.LIMIT:
        raise ValueError("over-budget attempts")
    accepted = {}
    for i, ticket in enumerate(tickets, 1):
        if ticket["attempt"] != i or ticket["status"] not in ("completed", "no_receipt"):
            raise ValueError("invalid reservation")
        if ticket["status"] == "completed":
            tid = ticket["thread_sha256"]
            if tid in accepted:
                raise ValueError("duplicate session")
            accepted[tid] = ticket
    for r in records:
        ticket = accepted.pop(r["thread_sha256"], {})
        if (
            ticket.get("stage") != r["stage"]
            or ticket.get("prompt_sha256") != r["prompt_sha256"]
            or (not r["stage"].endswith("-analyst") and ticket.get("n") != r["n"])
        ):
            raise ValueError("wrong replay or missing reservation")
    if accepted:
        raise ValueError("discarded response")
    return {
        "attempts": len(tickets),
        "without_receipt": len(tickets) - len(records),
        "attempts_sha": fingerprint(tickets),
    }


def review(plan, training, frozen, records, tickets=None):
    bundle, _, spec = study.prepare()
    if (
        plan["offline"] is False
        and plan["seal"] == ARCHIVE_PLAN
        and frozen["training_sha"] == ARCHIVE_TRAINING
    ):
        # Rebuild today's data, recipe and bindings. Verify the original runtime
        # against its pinned plan instead of claiming it ran today's adapters.
        spec["runtime"] = plan["plan"]["runtime"]
    engine = training["native"]
    parts = spec["partitions"]
    bodies = training["versions"]
    lookup = {fingerprint(v): v for v in bodies.values()}
    if (
        plan["plan"] != spec
        or fingerprint(spec) != plan["seal"]
        or frozen["plan_sha"] != plan["seal"]
        or frozen["training_sha"] != fingerprint(training)
        or plan["offline"] != frozen["offline"]
        or training["engine"] != "skillopt"
        or bodies["0"] != bundle.skill.split("\n---\n", 1)[1].strip()
        or any(engine[k] != v for k, v in spec["profile"].items())
        or engine["best_origin"] != frozen["best"]
        or engine["current_origin"] != frozen["current"]
        or fingerprint(bodies[str(engine["origins"][frozen["best"]])]) != frozen["body_sha"]
    ):
        raise ValueError("unverified trainer, source or freeze")
    verify_trace(training, parts["train"])
    count = len(records)
    if not (
        0 < count <= study.LIMIT and count == frozen["sessions"] == sum(training["calls"].values())
    ):
        raise ValueError("incomplete or over-budget receipts")
    seen = set()
    actual = Counter()
    usage = Counter()
    target_count = 0
    for n, r in enumerate(records, 1):
        if (
            r["n"] != n
            or r["status"] != "completed"
            or not r["thread_sha256"]
            or r["thread_sha256"] in seen
            or not r["answer"].strip()
        ):
            raise ValueError("unusable or repeated session")
        seen.add(r["thread_sha256"])
        actual[r["stage"], r["prompt_sha256"], r["answer"]] += 1
        target_count += r["stage"] in ("development", "validation")
        usage.update(r["usage"])
    if dict(usage) != frozen["usage"] or target_count != training["calls"]["target"]:
        raise ValueError("usage mismatch")
    billing = {} if plan["offline"] else check_attempts(tickets or [], records)
    expected = Counter()
    for e in [*training["edits"], *(x for x in engine["cross"] if "messages" in x)]:
        stage = e.get("stage", e.get("phase"))
        if stage in ("direct", "gepa") or any(
            bundle.items[uid].input["观测参数"] in "\n".join(e["messages"])
            for uid in parts["validation"]
        ):
            raise ValueError("invalid editing request")
        step = e.get("round", e.get("step"))
        h = study.probe.digest(study.dev.PREFIX + "\n".join(e["messages"]))
        expected[f"edit-{step}-{stage}", h, e["response"]] += 1

    validation = {}
    batches = []
    api = answer_model(bundle, spec["settings"])
    for i, b in enumerate(training["batches"]):
        phase = b["partition"]
        ids = parts[{"development": "train", "validation": "validation"}[phase]]
        if sorted(t["case"] for t in b["trials"]) != ids:
            raise ValueError("wrong partition or incomplete batch")
        body = lookup[b["body_sha"]]
        panel = {}
        for t in b["trials"]:
            uid = t["case"]
            req = request_body(bundle, "skill", body, uid, api=api)
            key = TrialKey("observatory", phase, uid, 1, b["body_sha"])
            grade = score_text(
                key, t["contract"], bundle.grader, t["answer"], bundle.reference(bundle.items[uid])
            )
            if (
                fingerprint(req) != t["request_sha"]
                or t["reused"]
                or grade.passed != t["passed"]
                or grade.fields != t["fields"]
            ):
                raise ValueError("mismatched request or result")
            h = study.probe.digest(
                study.dev.PREFIX + "\n".join(x["content"] for x in req["messages"])
            )
            expected[phase, h, t["answer"]] += 1
            panel[uid, 1] = grade
        if phase == "validation":
            validation[i] = panel
        batches.append(
            {
                "index": i,
                "partition": phase,
                "body_sha": b["body_sha"],
                "passed": sum(row.passed for row in panel.values()),
                "wrong": [uid for (uid, _), row in panel.items() if not row.passed],
            }
        )
    if actual != expected:
        raise ValueError("turns do not match actual solver and optimizer inputs")

    # Do not conflate later re-evaluations of an identical text with its original selection.
    best = 0
    if batches[0]["body_sha"] != fingerprint(bodies["0"]) or 0 not in validation:
        raise ValueError("missing baseline")
    gates = {e["step"]: e["detail"] for e in training["events"] if e["event"] == "gate"}
    rounds = []
    for s, track in zip(training["steps"], training["round_versions"], strict=True):
        trial = None
        if s["decision"] != "skip":
            # Cached proposals have no adjacent validation rollout. Only
            # pre-batch-reference archives use the original sequential format.
            trial = s.get("validation_batch", s["development_batch"] + 1)
            if (
                trial not in validation
                or batches[trial]["body_sha"] != s["body_sha"]
                or gates[s["round"]]["score"] != batches[trial]["passed"] / len(parts["validation"])
            ):
                raise ValueError("wrong validation evidence")
            if s["decision"] == "accept_new_best":
                best = trial
        rounds.append(
            {
                **track,
                "decision": s["decision"],
                "parent": s["parent"],
                "development_batch": s["development_batch"],
                "candidate_validation": trial,
                "candidate_vs_original": paired_delta(validation, 0, trial, study.SPEC["critical"]),
                "best_after_gate": best,
                "stages": s["edit_stages"],
            }
        )
    if "best_validation_batch" in engine:
        best = engine["best_validation_batch"]
    elif batches[best]["body_sha"] != frozen["body_sha"]:
        # The official final check can promote the last working document.
        best = max(validation)
    if (
        batches[best]["body_sha"] != frozen["body_sha"]
        or batches[best]["passed"] / len(parts["validation"])
        != engine["trace"]["best_selection_hard"]
    ):
        raise ValueError("unproven final selection")
    change = paired_delta(validation, 0, best, study.SPEC["critical"])
    comparisons = []
    for epoch in engine["trace"]["epochs"]:
        if not epoch["slow_pairs"]:
            continue
        previous, current = [
            x["batch"] for x in engine["cross"] if x["epoch"] == epoch["epoch"] and "batch" in x
        ]
        comparisons.append(
            {
                "epoch": epoch["epoch"],
                "previous_batch": previous,
                "current_batch": current,
                "identical_text": batches[previous]["body_sha"] == batches[current]["body_sha"],
                "correct": [batches[previous]["passed"], batches[current]["passed"]],
            }
        )
    return {
        "scope": "selection_only",
        "offline": frozen["offline"],
        "receipt_sha": fingerprint(records),
        "sessions": count,
        **billing,
        "calls": training["calls"],
        "usage": dict(usage),
        "rounds": rounds,
        "slow_update_inputs": comparisons,
        "batches": batches,
        "best_validation_batch": best,
        "change": change,
        "best": frozen["best"],
        "current": frozen["current"],
        "last_execution_seconds": frozen["seconds"],
    }


def replay(folder=ARCHIVE):
    plan, training, frozen, records = [
        read(folder / name)
        for name in ("plan.json", "training.json", "frozen.json", "receipts.json")
    ]
    result = review(plan, training, frozen, records, read(folder / "attempts.json"))
    if (
        result != read(folder / "report.json")
        or fingerprint((folder / "SKILL.md").read_text().split("\n---\n", 1)[1][:-1])
        != frozen["body_sha"]
    ):
        raise ValueError("report or selected Skill changed")
    return result


if __name__ == "__main__":
    checked = replay()
    print(checked["scope"], checked["sessions"], checked["best"], checked["change"])
