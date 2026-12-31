"""Offline postmortem. No model, training, or choice of winner from test answers."""

import csv
import gzip
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict

from packages.benchmark.materials import digest
from packages.benchmark.skillopt_retrospective import (
    ROOT,
    check,
    compare,
    grade,
    rescore,
    right,
    validation,
)
from packages.benchmark.skillopt_source_review import evaluate
from packages.optimizers.skillopt_runtime import REVISION, worker_args

DATA = ROOT / "2026-12-28"
OUT = DATA / "skillopt-three-audit"
SERIES = (
    "appendix-skill-01",
    "skillopt-v1-01",
    "skillopt-v2-01",
    "skillopt-v3-01",
    "skillopt-value-01",
    "skillopt-three-01",
)

PARSER = """
import json, sys, warnings
sys.path.insert(0,sys.argv[1])
from skillopt.utils.json_utils import extract_json, _top_level_brace_objects
out=[]
for text in json.load(sys.stdin):
    with warnings.catch_warnings(record=True) as notices:
        warnings.simplefilter("always")
        obj=extract_json(text)
        out.append([isinstance(obj,dict),len(_top_level_brace_objects(text)),any('json_repair not installed' in str(w.message) for w in notices)])
print(json.dumps(out))
"""


def parse(texts):
    with tempfile.TemporaryDirectory() as tmp:
        return json.loads(
            subprocess.run(
                [sys.executable, "-I", "-c", PARSER, worker_args(tmp, True)[2]],
                input=json.dumps(texts),
                capture_output=True,
                check=True,
                text=True,
            ).stdout
        )


def outputs(task, rows, part):
    by_case = {}
    for r in rows:
        k = r["case"]
        if str(k).startswith(part):
            check(k not in by_case, "repeated answer")
            by_case[k] = grade(r["content"], task["cases"][k]["expected_answer"])
    return by_case


def gate_inputs(scores):
    return [(int(ok), len(fields) / 5) for ok, fields in scores.values()]


def slice_scores(task, scores):
    totals = Counter()
    correct = Counter()
    for k, (ok, _) in scores.items():
        label = json.loads(task["cases"][k]["expected_answer"])["处理"]
        totals[label] += 1
        correct[label] += int(ok)
    return {k: f"{correct[k]}/{v}" for k, v in sorted(totals.items())}


def rental_label(text):
    """Independent reading of the four rental templates. Never supplied to an editor."""

    def extract(pattern):
        return tuple(map(int, re.search(pattern, text).groups()))

    if "共登记" in text:
        stock, repair, restored, locked, overlap = extract(
            r"共登记(\d+)台，送修(\d+)台中已有(\d+)台恢复。另有(\d+)台被借出，其中(\d+)台也列入送修"
        )
        old, need = extract(r"前单还缺(\d+)台，本次计划租(\d+)台")
    elif "合计" in text:
        stock, locked, repair, overlap, restored = extract(
            r"合计(\d+)台，锁定(\d+)台，维修册(\d+)台（两份名单交叉(\d+)台，另有(\d+)台修好"
        )
        old, need = extract(r"需先满足旧单(\d+)台，再处理新申请(\d+)台")
    elif "库中" in text:
        stock, locked, repair, overlap, restored = extract(
            r"库中(\d+)台，锁定(\d+)，维修(\d+)，二者交集(\d+)，维修内另有已修好(\d+)"
        )
        need, old = extract(r"本次申请(\d+)，须先处理旧单(\d+)")
    else:
        stock, repair, locked, overlap, restored = extract(
            r"在库(\d+)，维修(\d+)，锁定(\d+)，维修与锁定重叠(\d+)，维修中已修复(\d+)"
        )
        old, need = extract(r"旧单需(\d+)，本单要(\d+)")
    partial = "可以先交一部分" in text or ("可拆单" in text and "不可拆单" not in text)
    normal = stock - repair - locked + overlap
    free = max(0, normal + restored - old)
    if "撤销" in text or "非月结" in text:
        route = "关闭" if "撤销" in text else "等款"
        sent = wait = 0
    else:
        sent = need if free >= need else free if partial else 0
        wait = need - sent
        route = "全发" if not wait else "分发" if sent else "候补"
    return {
        "处理": route,
        "发运": sent,
        "排队": wait,
        "复查": sent > 0 and (wait > 0 or old + sent > normal),
        "快线": sent >= 2 and ("加急" in text or "急件" in text),
    }


def fleet_rows(study, task, group):
    for k, case in task["cases"].items():
        ref = rental_label(case["question"])
        check(ref == json.loads(case["expected_answer"]), "rental label drift " + k)
        if ref["处理"] != "分发":
            continue
        seen = set()
        for arm, run in group.items():
            if k.startswith("T") != (arm == "test"):
                continue
            for row in run["receipts"]:
                if row["case"] != k or row["role"] != "target" or row["shared"]:
                    continue
                if arm == "test":
                    check(row["system_sha"] not in seen, "duplicate test")
                    seen.add(row["system_sha"])
                try:
                    actual = json.loads(row["content"])
                except ValueError:
                    actual = None
                actual = actual if isinstance(actual, dict) else {}
                match = (
                    all(
                        type(actual.get(field)) is type(v) and actual[field] == v
                        for field, v in ref.items()
                    )
                    and actual.keys() == ref.keys()
                )
                check(
                    match == grade(row["content"], case["expected_answer"])[0], "partial mismatch"
                )
                yield [
                    study,
                    arm,
                    k,
                    row["n"],
                    row["system_sha"],
                    int(row.get("probe", False)),
                    ref["发运"],
                    ref["排队"],
                    actual.get("发运"),
                    actual.get("排队"),
                    actual.get("处理"),
                    int(match),
                ]


def review():
    partial = []
    paths = []
    gates = []
    pairs = []
    slices = []
    prompts = []
    replies = []
    first = defaultdict(list)
    repeat = []
    same_seed = []
    for study in SERIES:
        with gzip.open(DATA / study / "receipts.json.gz", "rt") as fp:
            record = json.load(fp)
        check(record["plan"]["revision"] == REVISION, "wrong upstream")
        for business, group in record["results"].items():
            task = record["plan"]["tasks"][business]
            frozen = record["frozen"][business]
            if business == "rental" and study != SERIES[0]:
                partial.extend(fleet_rows(study, task, group))
            test = rescore(task, group["test"], frozen)
            for arm, run in group.items():
                if arm == "test":
                    continue
                lead = [r for r in run["receipts"][:28] if not r["shared"]]
                if lead:
                    check(len(lead) == 28, "partial initial reuse")
                    for row in lead:
                        k = row["case"]
                        first[business, k].append(
                            (
                                row["request_sha256"] + digest(task["cases"][k]["expected_answer"]),
                                grade(row["content"], task["cases"][k]["expected_answer"]),
                            )
                        )
                if "trace" in run:
                    for row in run["receipts"]:
                        if row["role"] == "optimizer" and not row["shared"]:
                            prompts.append((study, business, arm, row["step"], row["n"]))
                            replies.append(row["content"])
                # The earlier appendix-off protocol has a different working-parent lifecycle.
                if study == SERIES[0]:
                    continue
                if "trace" in run:
                    vals = validation(task, run)
                    ids = [s.get("candidate_id") for s in run["trace"]["attempts"]]
                    actions = [s.get("upstream_action") for s in run["trace"]["attempts"]]
                else:
                    pool = defaultdict(list)
                    for r in run["receipts"]:
                        if str(r["case"]).startswith("V"):
                            pool[r["system_sha"]].append(r)
                    vals = {
                        i: outputs(task, pool[digest(txt)], "V")
                        for i, txt in [
                            (None, task["seed"]),
                            *((int(i), s) for i, s in run["versions"].items()),
                        ]
                    }
                    ids = [s["round"] for s in run["steps"]]
                    actions = [s["decision"] for s in run["steps"]]
                check(all(len(v) == 12 for v in vals.values()), "validation size")
                parent = None
                kept = []
                first_id = None
                for step, (i, action) in enumerate(zip(ids, actions, strict=True), 1):
                    if i is None:
                        check(action is None, "gate without candidate")
                    else:
                        before, after = vals[parent], vals[i]
                        delta = compare(before, after)
                        pairs.append([gate_inputs(before), gate_inputs(after)])
                        gates.append(
                            [
                                study,
                                business,
                                arm,
                                step,
                                action,
                                delta["net"],
                                delta["hurt"],
                                delta["lost"],
                            ]
                        )
                        if action.startswith("accept"):
                            parent = i
                            if first_id is None:
                                first_id = i
                    kept.append(parent)
                check(parent == run["retained"], "retained drift")
                labels = {"original": None, arm + "-r2": kept[1], arm + "-final": parent}
                if first_id is not None:
                    labels[arm + "-first"] = first_id
                for label, i in labels.items():
                    text = task["seed"] if i is None else run["versions"][str(i)]
                    check(text == frozen[label], "text mismatch")
                    slices.append(
                        [
                            study,
                            business,
                            arm,
                            label,
                            len(right(vals[i])),
                            len(right(test[label])),
                            json.dumps(slice_scores(task, vals[i]), ensure_ascii=False),
                            json.dumps(slice_scores(task, test[label]), ensure_ascii=False),
                        ]
                    )
                for start, end in [("original", "-final"), ("-first", "-final"), ("-r2", "-final")]:
                    src = start if start == "original" else arm + start
                    dst = arm + end
                    if src not in labels:
                        continue
                    changed = frozen[src] != frozen[dst]
                    v = compare(vals[labels[src]], vals[labels[dst]])
                    t = compare(test[src], test[dst])
                    paths.append(
                        [
                            study,
                            business,
                            arm,
                            start,
                            int(changed),
                            v["net"],
                            t["net"],
                            t["fixed"],
                            t["hurt"],
                            t["lost"],
                            int(t["clean"]),
                        ]
                    )
            if study == SERIES[-1]:

                def new_seed(arm, group=group, task=task):
                    return {
                        row["case"]: row
                        for row in group[arm]["receipts"]
                        if row["role"] == "target"
                        and not row["probe"]
                        and row["system_sha"] == digest(task["seed"])
                        and str(row["case"]).startswith("D")
                        and row["step"] > 1
                    }

                x, y = new_seed("official"), new_seed("enhanced")
                check(x.keys() == y.keys() and len(x) == 48, "unpaired seed")
                for k in x:
                    check(x[k]["request_sha256"] == y[k]["request_sha256"], "not identical request")
                    ref = task["cases"][k]["expected_answer"]
                    a, b = [grade(z[k]["content"], ref) for z in (x, y)]
                    same_seed.append(
                        [business, k, int(a[0]), int(b[0]), int(a[0] != b[0]), len(a[1] ^ b[1])]
                    )
    for (business, k), items in sorted(first.items()):
        check(
            len(items) == len(SERIES) and len({h for h, _ in items}) == 1,
            "seed reference request drift",
        )
        ok = [int(g[0]) for _, g in items]
        repeat.append([business, k, *ok, int(len(set(ok)) > 1)])
    for row, result in zip(gates, evaluate(pairs, True), strict=True):
        check(row[4] == result["hard"], "upstream decision drift")
    issues = [
        [*p, objects, missing]
        for p, (ok, objects, missing) in zip(prompts, parse(replies), strict=True)
        if not ok
    ]
    return {
        "partial": (
            "批次 路径 题号 请求 正文指纹 试答 预期发运 预期排队 实际发运 实际排队 实际处理 整题正确",
            partial,
        ),
        "paths": ("批次 业务 路径 起点 换稿 验证净增 新题净增 修复 误伤 字段损失 无损增益", paths),
        "gates": ("批次 业务 路径 步 决定 验证净增 验证误伤 验证字段损失", gates),
        "slices": ("批次 业务 路径 快照 验证正确 验收正确 验证按参考处理 验收按参考处理", slices),
        "repeat": ("业务 题号 附录 V1 V2 V3 两组 三组 正误波动", repeat),
        "same_seed": ("业务 题号 官方原稿答对 增强原稿答对 正误不同 字段对错不同数", same_seed),
        "parse": ("批次 业务 路径 步 请求编号 顶层对象数 触发缺依赖警告", issues),
    }, len(replies)


if __name__ == "__main__":
    tables, count = review()
    OUT.mkdir(parents=True, exist_ok=True)
    for label, (header, rows) in tables.items():
        with (OUT / (label + ".tsv")).open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            w.writerow(header.split())
            w.writerows(rows)
    print(count, {k: len(t[1]) for k, t in tables.items()})
