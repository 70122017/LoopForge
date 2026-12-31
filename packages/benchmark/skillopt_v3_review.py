"""V3 offline paired review. Audit coverage without inferring causality from warnings."""

import csv
import gzip
import json
from collections import Counter

from packages.benchmark.materials import load
from packages.benchmark.skillopt_refund import require
from packages.benchmark.skillopt_v2_review import summarize
from packages.benchmark.skillopt_v3_study import ARCHIVE


def history_step(step):
    v = step.get("verification", {})
    sample = v.get("history_sample", {})
    groups = Counter(sample.values())
    prior = step["cross_batch"]
    compared = prior["vs_working"]
    lost = {(f"D{i}", "$") for i in compared["regressed"]}
    lost.update(
        (f"D{row['case_id']}", k)
        for row in compared["lost_checks"]
        for k in row["fields"]
        if k.startswith("/")
    )
    sampled = {pair for pair in lost if pair[0] in sample}

    def warnings(trials):
        return {
            (k, field)
            for trial in trials
            for k, field in trial.get("earlier_development", {}).get("lost_checks", [])
            if field == "$" or field.startswith("/")
        }

    raw = warnings(v.get("trials", []))
    pool = v.get("pool_evidence", [])
    chosen = warnings([pool[i] for i in step.get("ranking", {}).get("selected_indices", [])])
    require(all(k in sample for k, _ in raw | chosen), "unsampled warning")

    def prior_pairs(name):
        return {(f"D{i}", field) for i, field in prior[name]}

    at_risk = prior_pairs("previous_repairs") - prior_pairs("working_repairs_missing")
    result = {
        "轮次": step["round"],
        "官方决定": step["decision"],
        "曾修复": groups["repaired"],
        "曾复发": groups["recurred"],
        "稳定正确": groups["stable"],
        "历史可比题": len(prior["case_ids"]),
        "父稿历史正确题": len(prior["case_ids"])
        - len(compared["remaining"])
        + len(compared["regressed"])
        - len(compared["fixed"]),
    }
    for field, label in ((False, "整题"), (True, "字段")):
        for k, pairs in [
            ("历史损失", lost),
            ("损失在抽样内", sampled),
            ("损失曾在原始试稿出现", lost & raw),
            ("损失曾在选中试稿出现", lost & chosen),
            ("此前修复且父稿正确", at_risk),
            ("其中本轮又丢失", at_risk & lost),
        ]:
            result[label + k] = sum(f.startswith("/") if field else f == "$" for _, f in pairs)
    return result


def tables(record, report):
    require(record["plan"]["mode"] == "v3", "wrong report")
    summary = []
    rounds = []
    for row, (name, arm) in zip(
        summarize(record, report),
        ((n, v) for n, b in report["businesses"].items() for v in b["arms"]),
        strict=True,
    ):
        run = record["results"][name][arm]
        details = report["measurements"]["paths"][name + "/" + arm]
        enabled = arm == "change"
        header = {"业务": row["业务"], "历史试答": "开启" if enabled else "关闭"}
        observed = details["calls"].get("history", 0)
        require(
            enabled or not observed and not details["history_feedback_steps"], "unexpected history"
        )
        summary.append(
            {
                **header,
                "历史试答请求": observed,
                "含历史证据的优化请求": sum(bool(r.get("history_input")) for r in run["receipts"]),
                **row,
            }
        )
        for step in run["trace"]["attempts"][1:]:
            if "cross_batch" in step:
                rounds.append({**header, **history_step(step)})
    return summary, rounds


if __name__ == "__main__":
    with gzip.open(ARCHIVE / "receipts.json.gz", "rt", encoding="utf-8") as stream:
        data = tables(json.load(stream), load(ARCHIVE / "summary.json"))
    for filename, rows in zip(("v3.tsv", "history.tsv"), data, strict=True):
        if rows:
            with (ARCHIVE / filename).open("x", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter="\t")
                writer.writeheader()
                writer.writerows(rows)
