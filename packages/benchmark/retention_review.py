"""Offline paired review. Keep candidate effects distinct from actions of the official gate."""

import gzip
import json
from collections import defaultdict

from packages.benchmark import retention_study as study
from packages.benchmark import rotating_retention as trials
from packages.benchmark import rotating_review as base
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require


def counts(rounds):
    """One observation per arm, round, task, case (and field), no duplicate trial claims."""
    report = {}
    for label, whole in (("whole", True), ("fields", False)):

        def count(key, whole=whole):
            return sum(item.endswith("$") == whole for step in rounds for item in step[key])

        selected = count("selected_repairs")
        kept = selected - count("not_preserved")
        report[label] = {
            "selected": selected,
            "kept": kept,
            "rate": kept / selected if selected else None,
            **{
                k: count(k)
                for k in (
                    "current_losses",
                    "unseen_in_selected_trials",
                    "older_losses",
                    "prior_repairs_missing_on_entry",
                    "prior_repairs_missing_after",
                )
            },
        }
    return report


def check_sharing(group, *, arms=study.VERSIONS, fork_at_rewrite=True):
    old, new = (group[v] for v in arms)
    prefix = new["shared_prefix"]
    require(
        prefix >= 28
        and (old["shared_prefix"] == prefix if fork_at_rewrite else old["shared_prefix"] >= prefix),
        "missing fork",
    )
    for run in (old, new):
        require(
            all(r["shared"] == (run is new and i < prefix) for i, r in enumerate(run["receipts"])),
            "unplanned reuse",
        )
    for x, y in zip(old["receipts"][:prefix], new["receipts"][:prefix], strict=True):
        require(
            all(
                x[k] == y[k]
                for k in ("case", "request_sha256", "content", "role", "input", "output", "probe")
            ),
            "non-identical prefix",
        )
    if not fork_at_rewrite:
        return prefix
    x, y = old["receipts"][prefix], new["receipts"][prefix]
    require(
        x["role"] == y["role"] == "optimizer" and x["request_sha256"] != y["request_sha256"],
        "rewrite did not fork",
    )
    return prefix


def path(n, task, v, run, frozen, scored, *, protocol=None, update_mode="rewrite_from_suggestions"):
    require(run["trace"]["decision_evidence"] == (protocol or "development_" + v), "protocol")
    require(
        all(
            frozen[k] == value
            for k, value in study.snapshots(task, v, run, update_mode=update_mode).items()
        ),
        "snapshot drift",
    )
    report = base.review_path(n, task, "B", run, update_mode=update_mode)
    audit = trials.audit(task, run, "B")
    for row in audit:
        # This diagnostic reconstructs v2 inputs and would be misleading for v1.
        row.pop("old_questions_in_added_evidence", None)
    report.update(combinations=audit, retention=counts(audit))
    pool = list(study.base.training(task, "B")["cases"])
    report["accepted_development"] = {
        k: [pool[i - 1] + field for i, field in items]
        for k, items in run["trace"]["dataloader"]["accepted_recurrence"].items()
    }
    return frozen_metrics(report, task, v, run, frozen, scored)


def frozen_metrics(report, task, v, run, frozen, scored):
    seed = scored[digest(task["seed"])]
    second = scored[digest(frozen[v + "-r2"])]
    final = scored[digest(frozen[v + "-final"])]
    compare = base.prior.compare
    report.update(
        final=compare(seed, final), step2=compare(seed, second), after2=compare(second, final)
    )
    # Follow the actual chronology, including a first acceptance later than step 2.
    chain = [task["seed"]]
    if report["accepted"]:
        first = scored[digest(frozen[v + "-first"])]
        report.update(first=compare(seed, first), later=compare(first, final))
        for step in report["training"]:
            if step["decision"] == "accepted" and (
                step["candidate"] == report["accepted"][0]
                or step["retained"] == report["training"][1]["retained"]
                or step["retained"] == report["accepted"][-1]
            ):
                text = run["versions"][str(step["candidate"])]
                if text != chain[-1]:
                    chain.append(text)
    report["holdout_recurrence"] = base.recurrence([scored[digest(t)] for t in chain])
    return report


def assess(record, *, experiment=study):
    require(record["plan"] == experiment.plan(), "plan drift")
    versions = experiment.VERSIONS
    joint = experiment is not study
    modes = getattr(experiment, "modes", dict.fromkeys(versions, "rewrite_from_suggestions"))
    usages = []
    groups = {}
    for n, t in record["plan"]["tasks"].items():
        group = record["results"][n]
        prefix = check_sharing(group, arms=versions, fork_at_rewrite=not joint)
        frozen = record["frozen"][n]
        expected = {"original": t["seed"]}
        for v in versions:
            expected.update(study.snapshots(t, v, group[v], update_mode=modes[v]))
        require(frozen == expected, "freeze mismatch")
        locked = group["test"]
        scored = defaultdict(dict)
        for row in locked["receipts"]:
            k, text = row["case"], row["system_sha"]
            require(
                k.startswith("T")
                and k not in scored[text]
                and not row["shared"]
                and row["role"] == "target",
                "invalid holdout",
            )
            scored[text][k] = base.grade(t, row)
        require(
            scored == locked["rows"]
            and set(scored) == set(map(digest, frozen.values()))
            and all(len(x) == 32 for x in scored.values()),
            "holdout mismatch",
        )
        u = base.prior.usage(locked["receipts"], [])
        require(u["requests"] <= 224 and u["micro"] <= 1500000, "test cap")
        usages.append(u)
        arms = {
            v: path(
                n,
                t,
                v,
                group[v],
                frozen,
                scored,
                protocol="development_v2" if joint else None,
                update_mode=modes[v],
            )
            for v in versions
        }
        usages.extend(a["usage"] for a in arms.values())
        groups[n] = {
            "arms": arms,
            "shared": prefix,
            "test_usage": u,
            f"{versions[1]}_vs_{versions[0]}": base.prior.compare(
                *(scored[digest(frozen[v + "-final"])] for v in versions)
            ),
        }
    total = {
        k: sum(u[k] for u in usages)
        for k in (
            "requests",
            "logical",
            "micro",
            "tokens",
            "cached",
            "retries",
            "target",
            "optimizer",
        )
    }
    require(total["logical"] <= 9248 and total["micro"] <= 31000000, "overall cap")
    combined = {}
    for v in versions:
        rows = [r for g in groups.values() for r in g["arms"][v]["combinations"]]
        combined[v] = {
            "all": counts(rows),
            "accepted": counts([r for r in rows if r["decision"] == "accepted"]),
        }
    return {
        "businesses": groups,
        "retention": combined,
        "total": total,
        "elapsed_seconds": record["elapsed_seconds"],
    }


def export(record, out, *, experiment=study):
    versions = experiment.VERSIONS
    pairs = [
        (x, y)
        for v in versions
        for x, y in (
            ("original", v + "-first"),
            (v + "-first", v + "-final"),
            (v + "-r2", v + "-final"),
        )
    ]
    return base.save_review(record, out, assess(record, experiment=experiment), pairs)


if __name__ == "__main__":
    if study.ARCHIVE.exists():
        saved = json.loads(gzip.decompress((study.ARCHIVE / "receipts.json.gz").read_bytes()))
        result = assess(saved)
        require(result == load(study.ARCHIVE / "summary.json"), "archive drift")
    else:
        result = export(base.collect(study.OUT, study.VERSIONS), study.ARCHIVE)
    print(result["total"], result["retention"])
