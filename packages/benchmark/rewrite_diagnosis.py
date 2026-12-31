"""Offline only. Follow the working copy and the accepted chain of rewrite-04 separately."""

import argparse
import asyncio
import csv
import gzip
import io
import json
import logging
import tempfile
from collections import Counter

from packages.benchmark import failure_study, sar_diagnosis, sar_review, sar_study
from packages.benchmark import rewrite_study as trial
from packages.benchmark.materials import digest
from packages.benchmark.skillopt_refund import require

ROOT = trial.EVIDENCE.with_name("rewrite-04")
HEADERS = {
    "steps": "业务 改法 步 上次入选步 结果 开发工作稿回执 反思与决策回执 开发候选回执 验证候选回执 "
    "工作摘要 候选摘要 候选附录变化 本步写回新增提醒 上次实际稿到工作稿丢字段 上次实际稿到工作稿恢复字段 "
    "工作稿到候选丢字段 工作稿到候选恢复字段 保留到候选开发丢字段 保留到候选开发恢复字段 "
    "保留到候选验证丢字段 保留到候选验证恢复字段 开发正确数起点保留工作候选 验证正确数起点保留候选 "
    "反思回执及可见开发题",
    "losses": "业务 改法 分区 步 上次入选步 结果 题号 项目 首次可见于 原稿 上次入选 工作稿 候选 "
    "保留回执 工作回执 候选回执 先前入选链已修复 后续入选首次恢复步 末稿 参考值",
}


def wrong_items(state):
    return failure_study.errors(state) | {f"{i}/整题" for i, fields in state.items() if fields}


def stage(partition, key, working, joint):
    if partition == "validation":
        return "候选（无工作稿验证）"
    if key in wrong_items(working):
        return "工作稿"
    return "候选（正文与附录同变）" if joint else "候选（正文变）"


def score(state):
    return sum(not fields for fields in state.values())


def pair(before, after):
    if after is None:
        return ["未测", "未测"]
    change = failure_study.delta(before, after)
    return ["、".join(change[k]) or "无" for k in ("lost", "restored")]


def receipt_index(run):
    index = {}
    rows = iter(r for r in run["receipts"] if r["role"] == "target")
    for batch in run["trace"]["batches"]:
        rr = [next(rows) for _ in batch["scores"]]
        require(len({r["case"] for r in rr}) == len(rr), "duplicate case")
        index[tuple(batch["execution_ids"])] = {r["case"]: r for r in rr}
    return index


def span(rows):
    ns = [r["n"] for r in rows]
    require(ns == list(range(ns[0], ns[-1] + 1)), "non-contiguous receipt span")
    return f"{ns[0]}–{ns[-1]}"


def value(rows, case, field, task):
    output = json.loads(rows[case]["content"])
    if field == "整题":
        return (
            "对"
            if digest(output) == digest(json.loads(task["cases"][case]["expected_answer"]))
            else "错"
        )
    return str(output[field])


def inspect(name, arm, task, run, meter, tables):
    from skillopt.optimizer.appendix import _strip_all_appendix_fields, extract_appendix_notes

    label = ["报名" if name == "course" else "印刷", arm]
    batches, states = sar_diagnosis.observations(run, task)
    idx = receipt_index(run)
    require(len(idx) == len(run["trace"]["batches"]), "reused batch id")
    scored = {}
    for batch in run["trace"]["batches"]:
        ids = tuple(batch["execution_ids"])
        cid = batch["candidate_id"]
        if cid is None or batches[ids][0] == digest(run["versions"][str(cid)]):
            scored[cid, batch["partition"]] = idx[ids]

    steps = run["trace"]["attempts"]
    accepted = {a["round"]: a["candidate_id"] for a in steps if a["decision"] == "accepted"}
    history = {0: None, **accepted}
    require([a["round"] for a in steps] == list(range(1, 7)), "incomplete run")
    previous, vid = 0, None
    actual = states[None]["train"]
    last_notes = None
    for step in steps:
        n = step["round"]
        parent = history[previous]
        cid = step.get("candidate_id")
        require(step["parent_candidate_id"] == parent, "parent drift")
        require(vid is None or step["parent_version_id"] == vid, "broken inheritance")
        ids = tuple(step["development_execution_ids"])
        sha, working = batches[ids]
        text = meter.bodies[sha]
        original = task["seed"] if parent is None else run["versions"][str(parent)]
        require(
            _strip_all_appendix_fields(text) == _strip_all_appendix_fields(original), "body drift"
        )
        if last_notes is not None:
            require(extract_appendix_notes(text) == last_notes, "flush drift")

        checks = step["appendix_checks"]
        flush = checks[-1]
        require(flush["stage"] == "flush", "missing flush")
        last_notes = flush["after"]
        cand = run["versions"][str(cid)] if cid is not None else None
        if cand is not None:
            require(
                _strip_all_appendix_fields(cand) != _strip_all_appendix_fields(text),
                "no body change",
            )
        joint = cand is not None and extract_appendix_notes(text) != extract_appendix_notes(cand)
        result = step["decision"]
        prev = states[parent]
        cur = states[cid] if cand is not None else {}
        opt = [r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == n]
        reflection = []
        visible = []
        for call, row in zip(step["calls"], opt, strict=True):
            if call["stage"] == "analyst":
                source, cases = meter.analysts[row["n"]]
                require(source == call["source"], "source drift")
                require(
                    all(bool(working[i]) == (source == "failure") for i in cases), "split drift"
                )
                reflection.append(f"{row['n']} {source} {','.join(cases)}")
                visible.extend(cases)
        require(Counter(visible) == Counter(working.keys()), "missing development evidence")
        tables["steps"].append(
            [
                *label,
                n,
                previous,
                result,
                span(idx[ids].values()),
                span(opt),
                *[
                    span(scored[cid, p].values()) if cand else "未测"
                    for p in ("train", "validation")
                ],
                sha[:12],
                digest(cand)[:12] if cand else "无",
                "同变" if joint else "不变" if cand else "无",
                len(flush["added"]),
                *pair(actual, working),
                *pair(working, cur.get("train")),
                *pair(prev["train"], cur.get("train")),
                *pair(prev["validation"], cur.get("validation")),
                *[
                    "→".join(str(score(v)) if v is not None else "未测" for v in seq)
                    for seq in (
                        [states[None]["train"], prev["train"], working, cur.get("train")],
                        [states[None]["validation"], prev["validation"], cur.get("validation")],
                    )
                ],
                " | ".join(reflection),
            ]
        )
        for part, current in cur.items():
            before = wrong_items(prev[part])
            final = wrong_items(states[run["retained"]][part])
            for key in sorted(wrong_items(current) - before):
                i, f = key.split("/")
                dev = part == "train"
                answer = json.loads(task["cases"][i]["expected_answer"])

                old, new = scored[parent, part], scored[cid, part]
                recovered = [
                    k
                    for k, v in accepted.items()
                    if k > n and key not in wrong_items(states[v][part])
                ]
                tables["losses"].append(
                    [
                        *label,
                        "开发" if dev else "验证",
                        n,
                        previous,
                        result,
                        i,
                        f,
                        stage(part, key, working, joint),
                        value(scored[None, part], i, f, task),
                        value(old, i, f, task),
                        value(idx[ids], i, f, task) if dev else "未测",
                        value(new, i, f, task),
                        old[i]["n"],
                        idx[ids][i]["n"] if dev else "未测",
                        new[i]["n"],
                        "是"
                        if any(
                            key in wrong_items(states[v][part])
                            for k, v in history.items()
                            if k < previous
                        )
                        else "否",
                        (recovered[0] if recovered else "未恢复") if n in accepted else "未入选",
                        "错" if key in final else "对",
                        "全对" if f == "整题" else str(answer[f]),
                    ]
                )
        actual = cur["train"] if n in accepted else working
        last_text = cand if n in accepted else text
        require(extract_appendix_notes(last_text) == flush["before"], "wrong flush parent")
        if n in accepted:
            previous = n
        vid = step.get("appendix_version_id") or (
            next(
                b["version_id"]
                for b in run["trace"]["batches"]
                if b["candidate_id"] == cid and b["partition"] == "validation"
            )
            if n in accepted
            else step["parent_version_id"]
        )
    require(history[previous] == run["retained"], "wrong final")


async def diagnose():
    tables = {k: [header.split()] for k, header in HEADERS.items()}
    with gzip.open(ROOT / "receipts.json.gz") as stream:
        saved = json.load(stream)
    require(set(saved["results"]) == {"course", "print"}, "missing task")
    with tempfile.TemporaryDirectory() as tmp:
        for name, group in saved["results"].items():
            require(set(group["search"]) == {"patch", "rewrite"}, "missing arm")
            task = sar_study.training_task(saved["plan"]["tasks"][name])
            for arm, run in group["search"].items():
                m = sar_review.replay_meter(tmp, name, arm, task, run, sar_diagnosis.TraceReplay)
                got = await trial.train(m, "offline")
                require(len(m.rows) == len(m.source), "incomplete replay")
                for field in (
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ):
                    require(digest(got[field]) == digest(run[field]), f"{name} {arm} {field} drift")
                inspect(name, arm, task, run, m, tables)
    return tables


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--export", action="store_true", help="create new TSV files without overwriting"
    )
    logging.disable(logging.INFO)
    args = parser.parse_args()
    for kind, rows in asyncio.run(diagnose()).items():
        require(all(len(r) == len(rows[0]) for r in rows), "table shape mismatch")
        out = io.StringIO()
        csv.writer(out, delimiter="\t", lineterminator="\n").writerows(rows)
        path = ROOT.with_name("rewrite-04-" + kind + ".tsv")
        if args.export:
            with path.open("x", encoding="utf-8", newline="") as dest:
                dest.write(out.getvalue())
        else:
            require(
                path.read_bytes() == out.getvalue().encode(), "replay differs from " + path.name
            )
        print(path.name, len(rows) - 1)


if __name__ == "__main__":
    main()
