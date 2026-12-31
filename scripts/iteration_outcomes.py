"""Regrade the completed V3 archive and verify saved offline reports without credentials."""

import argparse
import csv
import gzip
import json
from pathlib import Path

from packages.benchmark import gepa_skill_v3_review as audit
from packages.benchmark.materials import digest, load
from packages.evaluation.iteration_report import assess, assess_runs, observations
from scripts.iteration_offline import summary, write

ARCHIVE = Path(__file__).resolve().parents[1] / "docs/checkpoints"
V3 = ARCHIVE / "2026-12-28/gepa-skill-v3-01"


def replay_v3():
    with gzip.open(V3 / "receipts.json.gz", "rt", encoding="utf-8") as stream:
        record = json.load(stream)
    checked = audit.assess(record)
    if digest(checked) != digest(load(V3 / "summary.json")):
        raise ValueError("V3 archive changed")
    spec = record["plan"]
    if spec["delivery"] != "all five fields protected for reporting only":
        raise ValueError("unknown protection policy")
    groups = {}
    for business, group in checked["businesses"].items():
        panels = observations(group["observations"])
        critical = tuple(group["observations"][0]["fields"])
        for arm, train in group["training"].items():
            aliases = group["aliases"]
            first = arm + "-first"
            snapshots = {
                "original": "original",
                "first": first if first in record["frozen"][business] else None,
                "second": arm + "-r2",
                "final": arm + "-final",
            }
            if "pool" in train:
                pool = train["pool"]
                drafts = record["results"][business][arm]["drafts"]
                first_round = drafts[pool[1]]["round"] if len(pool) > 1 else None
            else:
                first_round = next(
                    (
                        n
                        for n, action in train["decisions"]
                        if action in ("accept", "accept_new_best")
                    ),
                    None,
                )
            cost = train["cost"]
            view = assess(
                panels,
                {k: aliases.get(v, v) for k, v in snapshots.items()},
                critical,
                questions=len(group["plan"]["cases"]),
                repeats=spec["repeats"],
                first_round=first_round,
                rounds=spec["rounds"],
                training_cost={
                    "including_shared": {
                        "requests": cost["logical"],
                        "micro_cny": cost["cap_micro"],
                    },
                    "charged": {"requests": cost["requests"], "micro_cny": cost["micro"]},
                },
            )
            view["selection"]["body_hashes"] = {
                k: digest(record["frozen"][business][v]) if v else None
                for k, v in snapshots.items()
            }
            research = view["research"]
            old = group["arms"][arm]
            for name, field in (
                ("original", "vs_seed"),
                ("first", "vs_first"),
                ("second", "vs_second"),
            ):
                diff = research["final_minus"][name]
                prev = old[field]
                if (diff is None) != (prev is None) or (
                    prev
                    and any(diff[k] != prev[k] for k in ("fixed", "harmed", "net", "harmed_fields"))
                ):
                    raise ValueError("historical paired scores changed")
            if research["all_repeats_correct"]["final"] != old["stable"]:
                raise ValueError("repeat mismatch")
            groups.setdefault(business, {})[arm] = view
    return {
        "source": checked["receipts_sha"],
        "mode": checked["mode"],
        "historical_usage": checked["usage"],
        "acceptance_usage": {k: g["test_usage"] for k, g in checked["businesses"].items()},
        "assessments": groups,
    }


def replay_simulation(folder):
    index = summary(folder)
    if index != load(folder / "summary.json") or index["mode"] != "simulation":
        raise ValueError("simulation archive changed")
    report = load(folder / "report.json")
    return {
        "source": index["targets_sha"],
        "acceptance_calls": index["acceptance_calls"],
        "assessments": {
            target: assess_runs(runs, report["targets"][target], index["preview"]["critical"])
            for target, runs in load(folder / "training.json").items()
        },
    }


def export_v3(data, output):
    # One row per comparison. A shared body can occur on multiple rows, never sum their prices.
    names = {
        "direct": "直接改稿",
        "official": "SkillOpt",
        "single": "GEPA 单稿",
        "double": "GEPA 双稿",
    }

    def status(value):
        return {True: "对", False: "错", None: "—"}[value]

    with (
        (output / "summary.tsv").open("x", encoding="utf-8", newline="") as a,
        (output / "trials.tsv").open("x", encoding="utf-8", newline="") as b,
    ):
        totals, trials = (csv.writer(f, delimiter="\t", lineterminator="\n") for f in (a, b))
        totals.writerow(
            [
                "业务",
                "路径",
                "独立题",
                "题次",
                "原稿正确",
                "首次入选正确",
                "第二轮正确",
                "末稿正确",
                "末稿两遍都对",
                "修复",
                "误伤",
                "净增",
                "首稿修复保留",
                "首稿修复复发",
                "第二轮后净增",
                "训练计价（含共用，元）",
                "关键字段损失",
                "选稿状态",
                "交付建议",
                "未通过原因",
            ]
        )
        trials.writerow(
            [
                "业务",
                "路径",
                "题号",
                "遍次",
                "原稿",
                "首次入选",
                "第二轮",
                "末稿",
                "净增",
                "首稿修复后复发",
                "相对原稿新增正确字段",
                "相对原稿丢失关键字段",
                "相对首稿丢失字段",
                "末稿答题计价（元）",
            ]
        )
        for name, arms in data["assessments"].items():
            for arm, view in arms.items():
                prefix = [{"rental": "租赁", "airing": "排播"}[name], names[arm]]
                r, risk = view["research"], view["delivery_risk"]
                delta, fixes, hits = r["final_minus"]["original"], r["first_repairs"], r["passed"]
                price = r["training_cost"]["including_shared"]["micro_cny"]
                state = {
                    "changed_body": "改稿",
                    "no_admission": "未入选",
                    "original_body": "与原稿同文",
                }[view["selection"]["outcome"]]
                reasons = {
                    "positive_net": "未净增",
                    "no_new_wrong_answers": "误伤原对题",
                    "no_critical_loss": "丢失关键字段",
                }
                totals.writerow(
                    [
                        *prefix,
                        r["questions"],
                        delta["comparable"],
                        hits["original"],
                        hits.get("first", "—"),
                        hits["second"],
                        hits["final"],
                        r["all_repeats_correct"]["final"],
                        delta["fixed"],
                        delta["harmed"],
                        delta["net"],
                        fixes["retained"] if fixes else "—",
                        fixes["relapsed"] if fixes else "—",
                        r["after_second"],
                        f"{price / 1e6:.6f}",
                        risk["critical_fields_lost"],
                        state,
                        "保留原稿" if risk["blockers"] else "送人工复核",
                        "、".join(reasons[x] for x in risk["blockers"]),
                    ]
                )
                for item in r["trials"]:
                    trials.writerow(
                        [
                            *prefix,
                            item["case"],
                            item["repeat"],
                            *(
                                status(item["passed"].get(k))
                                for k in ("original", "first", "second", "final")
                            ),
                            item["net"],
                            {True: "是", False: "否", None: "—"}[item["relapsed"]],
                            "、".join(item["gained_fields"]),
                            "、".join(item["critical_losses"]),
                            "、".join(item["lost_since_first"])
                            if item["lost_since_first"] is not None
                            else "—",
                            f"{item['final_answer_micro_cny'] / 1e6:.6f}",
                        ]
                    )


def main(output):
    base = ARCHIVE / "2026-12-29"
    v3 = replay_v3()
    stopped = load(base / "observatory-study-01/stopped.json")
    if stopped["stage"] != "shared_seed_incomplete":
        raise ValueError("unexpected interrupted run")
    result = {
        "external_calls": 0,
        "micro_cny": 0,
        "v3": v3,
        "simulations": {
            name: replay_simulation(base / name)
            for name in ("iteration-offline-01", "iteration-transfer-01/iteration")
        },
        "interrupted": {"stage": stopped["stage"], "research": None, "delivery_risk": None},
    }
    output.mkdir(parents=True, exist_ok=False)
    write(output / "outcomes.json", result)
    export_v3(v3, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    main(parser.parse_args().output)
