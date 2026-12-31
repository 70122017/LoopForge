"""Audit frozen V3 records only. No credential loader, network or selection changes."""

from __future__ import annotations

import argparse
import gzip
import json
from collections import Counter
from dataclasses import asdict
from types import SimpleNamespace

from packages.benchmark import gepa_skill_v3 as v
from packages.benchmark import skillopt_matched_review as previous
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.paired_review import usage
from packages.benchmark.skillopt_refund import require, write
from packages.evaluation.branch_review import contrast, panel
from packages.evaluation.comparison import (
    Candidate,
    Case,
    Plan,
    TrialKey,
    fingerprint,
    pair_metrics,
    review,
    score_text,
)


def collect(root):
    spec = load(root / "plan.json")
    done = load(root / "completed.json")
    frozen = load(root / "freeze.json")
    require(done["plan"] == digest(spec) and done["frozen"] == digest(frozen), "completion drift")
    results = {}
    for n in spec["tasks"]:
        base = root / n
        results[n] = {arm: load(base / arm / "search.json") for arm in v.ARMS}
        results[n]["tests"] = [
            load(base / f"test-{i + 1}" / "test.json") for i in range(spec["repeats"])
        ]
    return {"plan": spec, "frozen": frozen, "results": results, "completed": done}


class Playback(v.Search):
    def __init__(self, n, task, arm, run):
        rows = run["receipts"]
        super().__init__(
            n, v.WIDTHS[arm], SimpleNamespace(p=task), None, None, SimpleNamespace(rows=rows)
        )
        self.log = iter(rows)

    def dispatch(self, job):
        job.close()
        raise ValueError("unexpected transport in offline replay")

    def editor(self, prompt):
        from gepa.strategies.instruction_proposal import InstructionProposalSignature

        row = next(self.log)
        body = row["editor_input"]
        require(
            row["role"] == "optimizer"
            and digest(body) == row["request_sha256"]
            and body["messages"]
            == [{"role": "system", "content": v.SYSTEM}, {"role": "user", "content": prompt}]
            and body["model"] == v.site.MODEL
            and body["temperature"] == 0.7
            and body["max_tokens"] == 4096,
            "editor drift",
        )
        return InstructionProposalSignature.output_extractor(row["content"])["new_instruction"]

    def answers(self, pairs):
        for body, k in pairs:
            row = next(self.log)
            data = v.site.post(body, self.examples[k].question)
            if row["shared"]:
                data["temperature"] = 0.0
            require(
                row["role"] == "target"
                and row["case"] == k
                and row["system_sha"] == digest(body)
                and row["request_sha256"] == digest(data),
                "GEPA trial mismatch",
            )
            yield (
                row["content"],
                {
                    "calls": 1,
                    "input": row["input"],
                    "output": row["output"],
                    "seconds": row["elapsed_ms"] / 1000,
                    "micro_cny": row["cost"],
                },
            )


def replay(n, t, arm, run):
    session = Playback(n, v.matched.base.training(t, "B"), arm, run)
    r = v.optimize_session(session, 17, v.Schedule(v.matched.base.batches()))
    rebuilt = r.report()
    rebuilt.update(mode=run["mode"], micro_cny=run["micro_cny"])
    require(
        next(session.log, None) is None
        and all(canonical(run[k]) == canonical(data) for k, data in rebuilt.items()),
        "GEPA reconstruction drift",
    )
    scores = panel(r.validation)
    summaries = []
    for step in r.rounds:
        by = panel(step.development)
        choices = step.proposals
        parent = by[step.parent]
        copies = [i for i in choices if r.drafts[i].body == r.drafts[step.parent].body]
        validation = {
            name: delta(scores[step.parent], scores[name]) for name in choices if name in scores
        }
        summaries.append(
            {
                "parent": step.parent,
                "decisions": step.decisions,
                "same_as_parent": copies,
                "development": {name: delta(parent, by[name]) for name in choices},
                "validation": validation,
                "same_batch_contrast": contrast(by, step.parent, choices)
                if not copies
                and len(choices) == 2
                and len({r.drafts[i].body for i in choices}) == 2
                else None,
            }
        )
    fixes = {
        name: {k for k, row in rows.items() if row.passed and not scores["seed"][k].passed}
        for name, rows in scores.items()
    }
    possible = set.union(*fixes.values())
    distinct = set.union(
        *(
            items
            for name, items in fixes.items()
            if name == "seed" or r.drafts[name].body != r.drafts["seed"].body
        )
    )
    return {
        "steps": summaries,
        "best_id": r.best_id,
        "pool": r.pool,
        "validation_branch_recurrence": {
            name: recurrence(scores["seed"], scores[draft.parent], scores[name])
            for name, draft in r.drafts.items()
            if name in scores
            and draft.parent not in (None, "seed")
            and draft.body != r.drafts[draft.parent].body
            and r.drafts[draft.parent].body != r.drafts["seed"].body
        },
        "validation_fixed_somewhere": len(possible),
        "validation_fixed_by_nonseed_bodies": len(distinct),
        "validation_fixed_in_best": len(fixes[r.best_id]),
        "validation_scores": {k: sum(x.passed for x in rs.values()) for k, rs in scores.items()},
    }


def delta(a, b):
    require(set(a) == set(b) and a, "incomplete pair")
    d = pair_metrics([(a[k], b[k]) for k in a])
    d["net"] = d["fixed"] - d["harmed"]
    d["lossless"] = d["net"] > 0 and not d["harmed"] and not d["harmed_fields"]
    return d


def recurrence(seed, checkpoint, final):
    """Only observable changes between frozen snapshots, not inferred parentage."""
    whole = [k for k in seed if not seed[k].passed and checkpoint[k].passed]
    fields = [(k, f) for k in seed for f in checkpoint[k].correct - seed[k].correct]
    return {
        "repaired": len(whole),
        "lost": [k for k in sorted(whole) if not final[k].passed],
        "repaired_fields": len(fields),
        "lost_fields": [(*k, f) for k, f in sorted(fields) if f not in final[k].correct],
    }


def holdout(n, t, texts, tests, spec):
    require(len(tests) == spec["repeats"], "repeats")
    cases = tuple(
        Case(
            n,
            c["partition"],
            k,
            c["family_id"],
            fingerprint(c["question"]),
            fingerprint(c["expected_answer"]),
            fingerprint(spec["grader"]),
        )
        for k, c in t["cases"].items()
        if k.startswith("T")
    )
    plan, aliases = Plan(
        cases,
        tuple(Candidate(nm, {n: digest(body)}) for nm, body in texts.items()),
        spec["repeats"],
        {
            "model": spec["model"],
            "tools": [],
            "permissions": [],
            "requests": 416 * len(tests),
            "micro_cny": 2000000 * len(tests),
            "plan_sha": digest(spec),
        },
    ).deduplicated()
    owners = {digest(texts[k]): k for k in plan.ids}
    expected = dict(plan.expected())
    rows = []
    cost = Counter()
    for rep, test in enumerate(tests, 1):
        scored, u = v.matched.audit.score_test(t, test, texts, spec["test_cap_per_business_repeat"])
        cost.update(u)
        for r in test["receipts"]:
            name = owners[r["system_sha"]]
            k = r["case"]
            c = t["cases"][k]
            key = TrialKey(n, "locked_test", k, rep, name)
            require(
                r["request_sha256"] == digest(v.site.post(texts[name], c["question"])),
                "test input drift",
            )
            row = score_text(
                key,
                expected[key],
                v.site.GRADER,
                r["content"],
                c["expected_answer"],
                usage={
                    "calls": 1,
                    "input": r["input"],
                    "output": r["output"],
                    "seconds": r["elapsed_ms"] / 1000,
                    "micro_cny": r["cost"],
                },
            )
            old = scored[r["system_sha"]][k]
            require(
                old["ok"] == row.passed
                and {"/" + f for f in row.correct}
                == {x for x in old["checks"] if x.startswith("/")},
                "scoring mismatch",
            )
            rows.append(row)
    checked = review(plan, rows)
    scores = panel(checked)
    scores.update({name: scores[owner] for name, owner in aliases.items()})
    metrics = {}
    for arm in v.ARMS:
        final = scores[arm + "-final"]
        seed = scores["original"]
        second = scores[arm + "-r2"]
        first = scores.get(arm + "-first")
        reps = []
        for i in range(1, len(tests) + 1):
            sub = lambda data, i=i: {k: r for k, r in data.items() if k[1] == i}
            reps.append(
                {
                    "correct": sum(r.passed for r in sub(final).values()),
                    **delta(sub(seed), sub(final)),
                }
            )
        metrics[arm] = {
            "per_repeat": reps,
            "stable": sum(
                all(final[c.case, r].passed for r in range(1, len(tests) + 1)) for c in cases
            ),
            "vs_seed": delta(seed, final),
            "vs_first": delta(first, final) if first is not None else None,
            "vs_second": delta(second, final),
            "changed_after_two": second is not final,
            "recurrence_from_r2": recurrence(seed, second, final) if second is not final else None,
            "recurrence_from_first": recurrence(seed, first, final)
            if first is not None and first is not final
            else None,
            "lossless_every_repeat": all(r["lossless"] for r in reps),
            "snapshots": {
                name: sum(r.passed for r in scores[name].values())
                for name in texts
                if name == "original" or name.startswith(arm + "-")
            },
        }
    return {
        "aliases": aliases,
        "arms": metrics,
        "test_usage": dict(cost),
        "p0": checked.summary(),
        "double_vs_single": delta(scores["single-final"], scores["double-final"]),
        "plan": asdict(plan),
        "observations": [asdict(row) for row in rows],
    }


def assess(record):
    spec = record["plan"]
    require(spec == v.plan(spec["repeats"], mock=spec["mode"] == "mock"), "plan changed")
    require(
        record["completed"]["frozen"] == digest(record["frozen"])
        and record["completed"]["plan"] == digest(spec),
        "freeze checksum",
    )
    totals = Counter()
    businesses = {}
    for n, t in spec["tasks"].items():
        runs = record["results"][n]
        frozen = v.freeze(t, {arm: runs[arm] for arm in v.ARMS})
        require(frozen == record["frozen"][n], "frozen body changed")
        train = {}
        owner = runs["official"]["receipts"][:28]
        for arm in v.ARMS:
            run = runs[arm]
            rr = run["receipts"]
            cost = usage(rr, run["retries"])
            require(
                cost["logical"] <= 600
                and cost["cap_micro"] <= 3000000
                and all(r["shared"] == (i < 28 and arm != "official") for i, r in enumerate(rr)),
                "limits",
            )
            require(
                all(
                    x[k] == y[k]
                    for x, y in zip(owner, rr[:28], strict=True)
                    for k in ("case", "request_sha256", "input", "output", "content")
                ),
                "shared inputs",
            )
            totals.update(cost)
            if arm in v.WIDTHS:
                require(run["mode"] == spec["mode"], "mode drift")
                info = replay(n, t, arm, run)
            else:
                if spec["mode"] == "live":
                    previous.check_inputs(t, arm, run, frozen)
                info = {"decisions": [[i, act] for i, _, act in previous.gate_pairs(t, arm, run)]}
                if arm == "official":
                    info["all_steps"] = [s["decision"] for s in run["trace"]["attempts"]]
            train[arm] = {"cost": cost, **info}
        hold = holdout(n, t, frozen, runs["tests"], spec)
        totals.update(hold["test_usage"])
        businesses[n] = {"training": train, **hold}
    require(
        totals["logical"] <= spec["max_calls"] and totals["cap_micro"] <= spec["max_micro"],
        "cohort limits",
    )
    return {
        "businesses": businesses,
        "usage": dict(totals),
        "mode": spec["mode"],
        "elapsed_s": record["completed"]["elapsed_s"],
        "receipts_sha": digest(record),
        "plan_sha": digest(spec),
    }


def export_pairs(record, summary, path):
    """Independent strict JSON cross-check of the two GEPA recommendations."""
    table = [
        [
            "业务",
            "题号",
            "遍次",
            "题面",
            "参考答案",
            "原稿回答",
            "直接回答",
            "SkillOpt回答",
            "GEPA单稿回答",
            "GEPA双稿回答",
            "单稿正确",
            "双稿正确",
            "双稿修复字段",
            "双稿损失字段",
        ]
    ]
    actual = []
    for n, group in record["results"].items():
        texts = record["frozen"][n]
        cases = record["plan"]["tasks"][n]["cases"]
        current = summary["businesses"][n]
        counts = Counter()
        totals = Counter()
        for arm in v.ARMS:
            actual.extend(r for r in group[arm]["receipts"] if not r["shared"])
        for rep, test in enumerate(group["tests"], 1):
            actual.extend(test["receipts"])
            by = {(r["case"], r["system_sha"]): r["content"] for r in test["receipts"]}
            for k, c in cases.items():
                if not k.startswith("T"):
                    continue
                ref = json.loads(c["expected_answer"])
                values = {label: by[k, digest(text)] for label, text in texts.items()}
                parsed = {label: json.loads(value) for label, value in values.items()}
                hits = {
                    label: canonical(answer) == canonical(ref) for label, answer in parsed.items()
                }
                for label, ok in hits.items():
                    totals[label] += int(ok)

                def correct(arm, parsed=parsed, ref=ref):
                    obj = parsed[arm + "-final"]
                    return {
                        field
                        for field, expected in ref.items()
                        if field in obj and canonical(obj[field]) == canonical(expected)
                    }

                a, b = correct("single"), correct("double")
                before, after = hits["single-final"], hits["double-final"]
                counts.update(
                    fixed=int(after and not before),
                    harmed=int(before and not after),
                    fixed_fields=len(b - a),
                    harmed_fields=len(a - b),
                )
                table.append(
                    [
                        n,
                        k,
                        rep,
                        c["question"],
                        c["expected_answer"],
                        values["original"],
                        *(values[arm + "-final"] for arm in v.ARMS),
                        int(before),
                        int(after),
                        ",".join(sorted(b - a)),
                        ",".join(sorted(a - b)),
                    ]
                )
        require(
            all(current["double_vs_single"][k] == val for k, val in counts.items()),
            "pair disagreement",
        )
        for arm in v.ARMS:
            require(
                all(totals[k] == v_ for k, v_ in current["arms"][arm]["snapshots"].items()),
                "snapshot disagreement",
            )
    budget = summary["usage"]
    require(
        len(actual) + budget["retries"] == budget["requests"]
        and sum(r["input"] + r["output"] for r in actual) == budget["tokens"]
        and sum(r["cost"] for r in actual) == budget["micro"],
        "physical usage mismatch",
    )
    previous.table(path, table)


def archive(root, destination):
    record = collect(root)
    summary = assess(record)
    require(summary["mode"] == "live", "mock not publishable")
    require(not v.site.UNSAFE.search(canonical(record)), "unsafe archive content")
    destination.mkdir(parents=True, exist_ok=False)
    with gzip.open(destination / "receipts.json.gz", "xt", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False))
    write(destination / "summary.json", summary)
    export_pairs(record, summary, destination / "paired.tsv")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", action="store_true")
    args = parser.parse_args()
    if args.archive:
        summary = archive(v.OUT, v.ARCHIVE)
    else:
        with gzip.open(v.ARCHIVE / "receipts.json.gz", "rt") as stream:
            summary = assess(json.load(stream))
        require(canonical(summary) == canonical(load(v.ARCHIVE / "summary.json")), "report drift")
    print(summary["mode"], summary["usage"], summary["receipts_sha"])
