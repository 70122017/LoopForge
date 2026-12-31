"""Offline paired report for V2 and V3. Separate matched first steps from rounds exposed to feedback."""

import csv
import gzip
import json

from packages.benchmark.materials import load
from packages.benchmark.retention_review import counts
from packages.benchmark.rotating_review import grade
from packages.benchmark.skillopt_refund import require
from packages.benchmark.skillopt_v2_study import ARCHIVE


def before_feedback(task, data, shared):
    """The second development batch is answered independently before reflection."""

    def initial(arm):
        for row in data[arm]["receipts"][shared:]:
            if row["role"] != "target" or row["step"] != 2:
                break
            yield row

    pairs = list(zip(initial("control"), initial("change"), strict=True))
    require(
        all(
            x["request_sha256"] == y["request_sha256"] and x["case"].startswith("D")
            for x, y in pairs
        ),
        "unpaired second batch",
    )
    scores = [(grade(task, x), grade(task, y)) for x, y in pairs]
    return {
        "首次反馈前独立同请求对数": len(scores),
        "其中正误不同": sum(x["ok"] != y["ok"] for x, y in scores),
        "其中错字段集合不同": sum(set(x["wrong"]) != set(y["wrong"]) for x, y in scores),
    }


def summarize(record, report):
    for task, group in report["businesses"].items():
        data = record["results"][task]
        noise = before_feedback(record["plan"]["tasks"][task], data, group["shared"])
        for arm, path in group["arms"].items():
            run = data[arm]
            tr = run["trace"]["attempts"]
            calls = run["receipts"]
            prefix = group["shared"]
            require(
                all(r["step"] <= 1 for r in calls[:prefix])
                and all(r["step"] > 1 for r in calls[prefix:]),
                "first step was not completely shared",
            )
            options = record["plan"]["arms"][arm]
            repeats = options["repeat_mode"] == "feedback"
            feedback = [r for r in calls if r.get("repeat_input")]
            expected = (
                [
                    step["round"]
                    for step in tr
                    if step.get("combination_feedback", {}).get("sent_to")
                    and "repeat_measurement" in tr[step["round"] - 2]
                ]
                if repeats
                else []
            )
            require(sorted({r["step"] for r in feedback}) == expected, "feedback delivery drift")
            attempts = [c for c in path["combinations"] if c["round"] > 1]
            metrics = counts(attempts)
            whole = metrics["whole"]
            old = path["accepted_development"]

            def count(key, field=False, old=old):
                return sum(i.endswith("$") != field for i in old.get(key, []))

            added = sum(
                len(tr[c["round"] - 1]["verification"]["merged"]["development"]["fixed"])
                for c in attempts
            )
            exposure = 0
            correct = 0
            for c in attempts:
                step = tr[c["round"] - 1]
                prior = step["cross_batch"]
                current = step["verification"]["merged"]["development"]
                exposure += len(prior["case_ids"]) + current["total"]
                correct += (
                    len(prior["case_ids"])
                    - len(prior["vs_working"]["remaining"])
                    + len(prior["vs_working"]["regressed"])
                    - len(prior["vs_working"]["fixed"])
                    + current["parent_correct"]
                )
            yield {
                "业务": {"rental": "租赁", "airing": "排播"}[task],
                "复答反馈": "开启" if repeats else "关闭",
                "共用请求数": prefix,
                **noise,
                "含反馈的优化请求": len(feedback),
                "入选轮次": ",".join(str(i["round"]) for i in tr if i["decision"] == "accepted")
                or "无",
                "第2至4轮候选": len(attempts),
                "当批试稿修复": whole["selected"],
                "当批保住修复": whole["kept"],
                "当批另修": added - whole["kept"],
                "当批误伤": whole["current_losses"],
                "当批丢字段": metrics["fields"]["current_losses"],
                "历史批误伤": whole["older_losses"],
                "历史批丢字段": metrics["fields"]["older_losses"],
                "已见开发题次": exposure,
                "父稿正确题次": correct,
                "有后续入选稿的开发修复题数": count("observed_repairs"),
                "其中复发题数": count("relapsed"),
                "其中末稿仍错题数": count("still_wrong"),
                "有后续入选稿的修复字段数": count("observed_repairs", True),
                "其中复发字段数": count("relapsed", True),
                "新题原稿": path["final"]["before"],
                "首个入选": path.get("first", {}).get("correct", "无"),
                "第二轮保留": path["step2"]["correct"],
                "末稿": path["final"]["correct"],
                "末稿对原稿修复": len(path["final"]["fixed"]),
                "末稿对原稿误伤": len(path["final"]["regressed"]),
                "末稿对原稿丢字段": path["final"]["fields"],
                "后两轮净增": path["after2"]["net"],
                "后两轮修复": len(path["after2"]["fixed"]),
                "后两轮误伤": len(path["after2"]["regressed"]),
                "后两轮丢字段": path["after2"]["fields"],
                "通过验收": path["final"]["pass"],
                "训练逻辑请求": path["usage"]["logical"],
                "含共用部分估算元": path["usage"]["cap_micro"] / 1e6,
            }


if __name__ == "__main__":
    with gzip.open(ARCHIVE / "receipts.json.gz", "rt", encoding="utf-8") as f:
        rows = list(summarize(json.load(f), load(ARCHIVE / "summary.json")))
    with (ARCHIVE / "v2.tsv").open("x", encoding="utf-8-sig", newline="") as f:
        table = csv.DictWriter(f, fieldnames=list(rows[0]), delimiter="\t")
        table.writeheader()
        table.writerows(rows)
