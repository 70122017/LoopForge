"""Offline audit of the recorded basis-01 run. No new model responses or selection."""

import argparse
import asyncio
import csv
import gzip
import io
import json
import logging

from packages.benchmark import basis_study, rewrite_review, sar_diagnosis
from packages.benchmark import rewrite_diagnosis as path
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require

ROOT = basis_study.EVIDENCE
HEADERS = {
    **path.HEADERS,
    "notes": "业务 反馈 产生步 官方决定 反思回执 来源 反思可见开发题 本条处理 首次写入步 首次来源回执 首次进入工作步 首次进入入选步 末稿含该提醒 提醒",
    "holdout": "业务 反馈 题号 项目 原稿 首个入选 末稿 参考值 原稿回执 首稿回执 末稿回执 相对原稿误伤 相对首稿误伤 首稿修好后复发",
}


def sources(run, event, meter):
    """Read notes from the response, matching the installed version's analyst parsing."""
    from skillopt.gradient.reflect import extract_json
    from skillopt.optimizer.skill_aware import extract_appendix_notes

    rows = [r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == event["round"]]
    for call, row in zip(event["calls"], rows, strict=True):
        if call["stage"] != "analyst":
            continue
        source, cases = meter.analysts[row["n"]]
        parsed = extract_json(row["content"]) or {}
        notes = extract_appendix_notes(parsed) if "patch" in parsed or source == "failure" else []
        require(notes == call.get("appendix_notes", []), "analyst response drift")
        for text in notes:
            yield row["n"], source, ",".join(cases), text


def trace(name, arm, meter, run, tables):
    from skillopt.optimizer.appendix import (
        _canonicalize,
        append_to_appendix_field,
        extract_appendix_notes,
        inject_empty_appendix_field,
    )

    path.inspect(name, arm, meter.p, run, meter, tables)
    title = ["报名" if name == "course" else "印刷", arm]
    attempts = run["trace"]["attempts"]
    versions = run["versions"]
    batches = run["trace"]["batches"]
    ids = {b["candidate_id"]: b["version_id"] for b in batches if b["partition"] == "validation"}
    receipts = path.receipt_index(run)
    working = inject_empty_appendix_field(meter.p["seed"])
    previous = None
    best = None
    seen = {}
    accepted = {
        e["round"]: extract_appendix_notes(versions[str(e["candidate_id"])])
        for e in attempts
        if e["decision"] == "accepted"
    }
    final = extract_appendix_notes(versions[str(run["retained"])])
    for event, update, step in zip(
        attempts, run["trace"]["appendix"][1:], tables["steps"][-6:], strict=True
    ):
        n, cid = event["round"], event["candidate_id"]
        current = tuple(event["development_execution_ids"])
        candidate = versions[str(cid)]
        before = extract_appendix_notes(working)
        require(
            all(row["system_sha"] == digest(working) for row in receipts[current].values()),
            "working document differs from previous flush",
        )
        require(extract_appendix_notes(candidate) == before, "candidate also edited appendix")
        action = event["upstream_action"]
        require(action in ("accept_new_best", "reject") and update["round"] == n, "gate drift")
        if action == "accept_new_best":
            best = cid
            working = candidate
        require(
            update["best_version_id"] == ids[best]
            and update["parent_version_id"]
            == (ids[cid] if best == cid else event["parent_version_id"]),
            "wrong gate or flush parent",
        )
        raw = list(sources(run, event, meter))
        if raw:
            working = append_to_appendix_field(working, [x[-1] for x in raw])
        after = extract_appendix_notes(working)
        flush = event["appendix_checks"][-1]
        require(
            flush["before"] == before
            and flush["after"] == after
            and flush["added"] == after[len(before) :]
            and after[: len(before)] == before,
            "official note merge differs",
        )
        for receipt, source, cases, text in raw:
            key = _canonicalize(text)
            fresh = key not in seen
            origin, number = seen.setdefault(key, (n, receipt))
            first = next(
                (k for k, notes in accepted.items() if key in map(_canonicalize, notes)), "无"
            )
            tables["notes"].append(
                [
                    *title,
                    n,
                    action,
                    receipt,
                    source,
                    cases,
                    "新增" if fresh else "去重",
                    origin,
                    number,
                    origin + 1 if origin < len(attempts) else "无",
                    first,
                    "是" if key in map(_canonicalize, final) else "否",
                    text,
                ]
            )
        require(list(seen) == list(map(_canonicalize, after)), "note origins drift")
        step.extend(
            [
                action,
                event["parent_version_id"],
                ids[cid],
                update["version_id"],
                ids[best],
                len(before),
                len(raw),
                len(after),
                len(extract_appendix_notes(versions[str(best)])),
                "复用" if previous == current else "实答",
            ]
        )
        previous = (
            next(
                tuple(b["execution_ids"])
                for b in batches
                if b["candidate_id"] == cid and b["partition"] == "train"
            )
            if best == cid
            else current
        )
    require(best == run["retained"], "wrong selected text")


def holdout(name, group, task, table):
    """Only the three tested snapshots are observable; never interpolate intermediate test answers."""
    test = group["test"]
    by_pair = {(r["system_sha"], r["case"]): r for r in test["receipts"]}
    for arm in basis_study.ARMS:
        hashes = [
            digest(group["frozen"]["texts"][key])
            for key in ("original", arm + "-first", arm + "-final")
        ]
        for case, row in task["cases"].items():
            if row["partition"] != "locked_test":
                continue
            expected = json.loads(row["expected_answer"])
            replies = [by_pair[h, case] for h in hashes]
            scores = [test["rows"][h][case] for h in hashes]
            for field, answer in [*expected.items(), ("整题", "对")]:
                if field == "整题":
                    wrong = [not s["ok"] for s in scores]
                    values = ["错" if v else "对" for v in wrong]
                else:
                    wrong = [field in s["wrong"] for s in scores]
                    values = [json.loads(r["content"])[field] for r in replies]
                old, first, end = wrong
                if end and not (old and first):
                    table.append(
                        [
                            "报名" if name == "course" else "印刷",
                            arm,
                            case,
                            field,
                            *values,
                            answer,
                            *(r["n"] for r in replies),
                            not old,
                            not first,
                            old and not first,
                        ]
                    )


async def diagnose():
    tables = {k: [header.replace("改法", "反馈").split()] for k, header in HEADERS.items()}
    tables["steps"][0].extend(
        [
            "官方决定",
            "工作版本",
            "候选版本",
            "写回版本",
            "最佳版本",
            "候选提醒数",
            "原始提醒数",
            "写回后提醒数",
            "最佳稿提醒数",
            "工作作答",
        ]
    )
    record = json.loads(gzip.decompress((ROOT / "receipts.json.gz").read_bytes()))
    report = rewrite_review.audit(record, trial=basis_study)
    saved = load(ROOT / "summary.json")
    for name, group in record["results"].items():
        for dev in saved["businesses"][name]["development"].values():
            dev.pop("failure_inputs")
        holdout(name, group, record["plan"]["tasks"][name], tables["holdout"])
    require(digest(report) == digest(saved), "original summary drift")
    await rewrite_review.replay(
        record,
        trial=basis_study,
        meter_type=sar_diagnosis.TraceReplay,
        inspect_run=lambda *args: trace(*args, tables),
    )
    return tables


def render(rows):
    require(all(len(row) == len(rows[0]) for row in rows), "bad columns")
    stream = io.StringIO()
    csv.writer(stream, delimiter="\t", lineterminator="\n").writerows(rows)
    return stream.getvalue().encode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    for name, rows in asyncio.run(diagnose()).items():
        dest = ROOT.parent / f"basis-01-{name}.tsv"
        content = render(rows)
        if args.export:
            with dest.open("xb") as f:
                f.write(content)
        else:
            require(dest.read_bytes() == content, "changed " + dest.name)
        print(name, len(rows) - 1)


if __name__ == "__main__":
    main()
