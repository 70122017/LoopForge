"""Offline ledger audit for the equal-cap direct vs enhanced comparison."""

from collections import defaultdict

from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require
from packages.benchmark.skillopt_version_review import check_run, offline
from packages.benchmark.skillopt_versions import joint

review = joint.review
base = review.base
compare = base.prior.compare


def official_texts(task, group):
    run = group["official"]
    require(
        review.check_sharing(group, arms=("enhanced", "official"), fork_at_rewrite=False) == 28,
        "seed sharing",
    )
    return official_snapshots(task, run)


def official_snapshots(task, run):
    joint.validate_trace(run, "on", verify_suggestions=False)
    trace = run["trace"]
    require(
        not {
            "proposal_verification",
            "decision_evidence",
            "history_probes",
            "repeat_mode",
            "skillopt_prompt_profile",
        }.intersection(trace)
        and not any(r["probe"] or r.get("observation") for r in run["receipts"]),
        "unexpected enhancement",
    )
    for step in trace["attempts"]:
        require(
            not {
                "verification",
                "decision_inputs",
                "combination_feedback",
                "repair_context",
                "repeat_measurement",
            }.intersection(step),
            "custom feedback",
        )
        if "upstream_action" not in step:
            require(
                step["decision"] == "skip_no_rewrite"
                and step.get("candidate_id") is None
                and step["rewrite"]["candidate_sha256"] is None,
                "unexplained missing official gate",
            )
            continue
        require(
            (step["decision"] == "accepted")
            == (step["upstream_action"] in ("accept", "accept_new_best")),
            "local veto",
        )
    return joint.prior.snapshots(task, "official", run, verify_suggestions=False)


def score_test(t, locked, frozen, cap):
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
    usage = base.prior.usage(locked["receipts"], [])
    require(usage["requests"] <= cap[0] and usage["micro"] <= cap[1], "test cap")
    return scored, usage


def direct_report(run, frozen, scored):
    u = base.prior.usage(run["receipts"], run["retries"])
    require(
        u["logical"] <= 2200 and u["cap_micro"] == run["peak_uncached_micro_cny"] <= 7000000,
        "direct cap",
    )
    seed, second, final = [
        scored[digest(frozen[k])] for k in ("original", "direct-r2", "direct-final")
    ]
    accepted = [s["round"] for s in run["steps"] if s["decision"].startswith("accept")]
    report = {
        "usage": u,
        "accepted": accepted,
        "training": run["steps"],
        "final": compare(seed, final),
        "step2": compare(seed, second),
        "after2": compare(second, final),
    }
    chain = [seed]
    if accepted:
        first = scored[digest(frozen["direct-first"])]
        report.update(first=compare(seed, first), later=compare(first, final))
        for i in sorted({accepted[0], run["steps"][1]["retained"] or 0, accepted[-1]} - {0}):
            entry = scored[digest(run["versions"][str(i)])]
            if entry is not chain[-1]:
                chain.append(entry)
    report["holdout_recurrence"] = base.recurrence(chain)
    return report


def training_deltas(task, run, steps):
    """Only ordinary attempts, over development cases open at that step. Cache by text for direct edits."""
    rows = [
        r
        for r in run["receipts"]
        if r["role"] == "target" and not r["probe"] and r["case"].startswith("D")
    ]
    by_text = defaultdict(dict)
    changes = []

    def answers(i):
        return by_text[digest(run["versions"].get(str(i), task["seed"]))]

    for step in steps:
        n = step["round"]
        for row in rows:
            if row["step"] == n:
                by_text[row["system_sha"]][row["case"]] = base.grade(task, row)
        candidate = step.get("candidate", n)
        if candidate is None:
            continue
        left, right = answers(step["parent"]), answers(candidate)
        require(set(left) == set(right) and len(left) == 16 * n, "development coverage")
        changes.append(
            {
                "round": n,
                "accepted": step["retained"] == candidate,
                "changed": left is not right,
                **compare(left, right),
            }
        )
    final = answers(steps[-1]["retained"])
    for step in changes:
        step["recovered_by_final"] = [
            k + "/" + f
            for k, fields in step["lost"].items()
            for f in fields
            if "/" + f in final[k]["checks"]
        ]
        step["restored_questions"] = [k for k in step["regressed"] if final[k]["ok"]]
    return changes


def assess(study, record):
    from packages.benchmark.skillopt_value_study import direct_texts

    plan = study.plan()
    require(record["plan"] == plan, "plan drift")
    usages = []
    groups = {}
    epochs = [{} for _ in range(3)]
    for n, t in plan["tasks"].items():
        group = record["results"][n]
        prefix = review.check_sharing(group, arms=("enhanced", "direct"), fork_at_rewrite=False)
        require(prefix == 28, "unexpected reuse")
        a, b = group["enhanced"], group["direct"]
        joint.validate_trace(a, "on")
        expected = {
            "original": t["seed"],
            **joint.prior.snapshots(t, "enhanced", a),
            **direct_texts(joint.base.training(t, "B"), b),
        }
        if "official" in study.VERSIONS:
            expected.update(official_texts(t, group))
        frozen = record["frozen"][n]
        require(frozen == expected, "freeze mismatch")
        scored, test_usage = score_test(t, group["test"], frozen, plan["test_cap"])
        enhanced = review.path(n, t, "enhanced", a, frozen, scored, protocol="development_v2")
        enhanced["measurements"] = check_run(a, t, plan["arms"]["enhanced"], n, epochs)
        direct = direct_report(b, frozen, scored)
        for run, report in ((a, enhanced), (b, direct)):
            report["development_deltas"] = training_deltas(t, run, report["training"])
        usages.extend([enhanced["usage"], direct["usage"], test_usage])
        groups[n] = {
            "arms": {"enhanced": enhanced, "direct": direct},
            "shared": prefix,
            "test_usage": test_usage,
            "enhanced_vs_direct": compare(
                scored[digest(frozen["direct-final"])], scored[digest(frozen["enhanced-final"])]
            ),
        }
        if "official" in study.VERSIONS:
            run = group["official"]
            official = base.review_path(n, t, "B", run, verify_suggestions=False)
            official["development_deltas"] = training_deltas(t, run, official["training"])
            groups[n]["arms"]["official"] = review.frozen_metrics(
                official, t, "official", run, frozen, scored
            )
            usages.append(official["usage"])
            for x, y in (("direct", "official"), ("official", "enhanced")):
                groups[n][y + "_vs_" + x] = compare(
                    scored[digest(frozen[x + "-final"])], scored[digest(frozen[y + "-final"])]
                )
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
    require(
        total["logical"] <= plan["max_calls"] and total["micro"] <= plan["max_micro"], "total cap"
    )
    return {
        "businesses": groups,
        "total": total,
        "elapsed_seconds": record["elapsed_seconds"],
        "repeat": offline.repeat_scores(epochs) if epochs[0] else None,
    }


def verify_table(directory):
    """Recompute every whole and field difference directly from the exported answers."""
    import csv
    import json

    summary = json.loads((directory / "summary.json").read_text())
    answers = defaultdict(dict)
    with (directory / "paired.tsv").open(encoding="utf-8-sig") as stream:
        for row in csv.DictReader(stream, delimiter="\t"):
            target = answers[row["业务"], row["版本"]]
            k = row["题号"]
            expected = json.loads(row["参考"])
            try:
                actual = json.loads(row["实际"])
            except ValueError:
                actual = None
            good = {
                f
                for f, x in expected.items()
                if isinstance(actual, dict) and type(actual.get(f)) is type(x) and actual[f] == x
            }
            ok = len(good) == len(expected) and set(actual) == set(expected)
            require(k not in target and ok == bool(int(row["正确"])), "answer table drift")
            target[k] = (ok, good)

    def check(n, x, y, delta):
        left, right = answers[n, x], answers[n, y]
        require(len(left) == 32 and left.keys() == right.keys(), "incomplete table")
        fixed = {k for k in left if right[k][0] and not left[k][0]}
        lost = {k for k in left if left[k][0] and not right[k][0]}
        fields = {k: sorted(left[k][1] - right[k][1]) for k in left if left[k][1] - right[k][1]}
        require(
            set(delta["fixed"]) == fixed
            and set(delta["regressed"]) == lost
            and delta["lost"] == fields
            and sum(map(len, fields.values())) == delta["fields"]
            and sum(r[0] for r in right.values()) == delta["correct"]
            and sum(len(r[1]) for r in right.values()) == delta["field_correct"],
            "table totals",
        )

    for n, g in summary["businesses"].items():
        if "enhanced" in g["arms"]:
            check(n, "direct-final", "enhanced-final", g["enhanced_vs_direct"])
        if "official" in g["arms"]:
            check(n, "direct-final", "official-final", g["official_vs_direct"])
            if "enhanced" in g["arms"]:
                check(n, "official-final", "enhanced-final", g["enhanced_vs_official"])
        for arm, r in g["arms"].items():
            for label, x, y in [
                ("final", "original", arm + "-final"),
                ("first", "original", arm + "-first"),
                ("step2", "original", arm + "-r2"),
                ("after2", arm + "-r2", arm + "-final"),
                ("later", arm + "-first", arm + "-final"),
            ]:
                if label in r:
                    check(n, x, y, r[label])
    return summary


def export(directory):
    import csv

    report = verify_table(directory)
    with (directory / "value.tsv").open("w", encoding="utf-8-sig", newline="") as stream:
        table = csv.writer(stream, delimiter="\t")
        table.writerow(
            [
                "业务",
                "路径",
                "入选轮次",
                "原稿/32",
                "首个入选/32",
                "第二轮保留/32",
                "末稿/32",
                "末稿较首个入选",
                "末稿较第二轮",
                "修复原错题",
                "原错题数",
                "误伤原对题",
                "原对题数",
                "丢失原对字段",
                "末稿正确字段/160",
                "验收通过",
                "含共用训练请求",
                "含共用训练估算元",
            ]
        )
        for n, g in report["businesses"].items():
            labels = {
                "direct": "直接改稿",
                "official": "官方 SkillOpt",
                "enhanced": "增强 SkillOpt",
            }
            for arm, label in labels.items():
                if arm not in g["arms"]:
                    continue
                r = g["arms"][arm]
                final = r["final"]
                table.writerow(
                    [
                        "租赁" if n == "rental" else "排播",
                        label,
                        "、".join(map(str, r["accepted"])) or "无",
                        final["before"],
                        r.get("first", {}).get("correct", "不适用"),
                        r["step2"]["correct"],
                        final["correct"],
                        r.get("later", {}).get("net", "不适用"),
                        r["after2"]["net"],
                        len(final["fixed"]),
                        32 - final["before"],
                        len(final["regressed"]),
                        final["before"],
                        final["fields"],
                        final["field_correct"],
                        "是" if final["pass"] else "否",
                        r["usage"]["logical"],
                        r["usage"]["cap_micro"] / 1e6,
                    ]
                )
    return report["total"]


def export_decisions(directory):
    """Keep the upstream choice, its implementation and training outcomes separately visible."""
    import csv
    import gzip
    import json

    report = verify_table(directory)
    with gzip.open(directory / "receipts.json.gz", "rt", encoding="utf-8") as stream:
        data = json.load(stream)
    with (directory / "decisions.tsv").open("w", encoding="utf-8-sig", newline="") as stream:
        table = csv.writer(stream, delimiter="\t")
        table.writerow(
            [
                "业务",
                "路径",
                "轮次",
                "起始稿编号",
                "建议池大小",
                "模型申请条数",
                "框架采用条数",
                "截断",
                "回退",
                "本轮自研决策输入次数",
                "开发对照数",
                "相对父稿修复",
                "相对父稿误伤",
                "损失字段",
                "末稿恢复其中字段",
                "候选验证正确/12",
                "官方决定",
                "入选",
                "保留稿编号",
            ]
        )
        for name, group in data["results"].items():
            for arm, title in (
                ("direct", "直接改稿"),
                ("official", "官方 SkillOpt"),
                ("enhanced", "增强 SkillOpt"),
            ):
                if arm not in group:
                    continue
                run = group[arm]
                r = report["businesses"][name]["arms"][arm]
                steps = r["training"]
                trace = run["steps"] if arm == "direct" else run["trace"]["attempts"]
                deltas = {x["round"]: x for x in r["development_deltas"]}
                for step, raw in zip(steps, trace, strict=True):
                    lr = raw.get("lr_decision", {})
                    n = step["round"]
                    delta = deltas.get(n)
                    decision = (
                        raw["decision"]
                        if arm == "direct"
                        else raw.get("upstream_action", raw["decision"])
                    )
                    accepted = decision in ("accept", "accept_new_best")
                    require(
                        accepted
                        == (
                            step["retained"] == n
                            if arm == "direct"
                            else step["decision"] == "accepted"
                        ),
                        "decision disagreement",
                    )
                    table.writerow(
                        [
                            "租赁" if name == "rental" else "排播",
                            title,
                            n,
                            step["parent"] or 0,
                            lr.get("available_update_items"),
                            lr.get("raw_learning_rate"),
                            lr.get("learning_rate"),
                            lr.get("clamped"),
                            lr.get("fallback"),
                            len(raw.get("decision_inputs", [])),
                            16 * n,
                            len(delta["fixed"]) if delta else None,
                            len(delta["regressed"]) if delta else None,
                            delta["fields"] if delta else None,
                            len(delta["recovered_by_final"]) if delta else None,
                            step.get("validation", step.get("scores", {}).get("V")),
                            decision,
                            accepted,
                            step["retained"] or 0,
                        ]
                    )


if __name__ == "__main__":
    import argparse

    from packages.benchmark.skillopt_value_study import ARCHIVE

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--three-way", action="store_true")
    args = parser.parse_args()
    if args.three_way:
        ARCHIVE = ARCHIVE.with_name("skillopt-three-01")
        export_decisions(ARCHIVE)
    print(export(ARCHIVE))
