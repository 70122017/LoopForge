"""Read-only evidence extraction for the paired study. No model calls or semantic judge."""

import argparse
import csv
import gzip
import io
import json

from packages.benchmark.minibatch_study import EVIDENCE
from packages.benchmark.skillopt_refund import require


def render(record):
    out = io.StringIO()
    table = csv.writer(out, delimiter="\t", lineterminator="\n")
    table.writerow(
        ["任务", "批大小", "步", "决定", "位置", "回执或候选", "动作", "状态", "复核或多印相关原文"]
    )
    for name, pair in record["results"].items():
        for arm, run in pair["search"].items():
            for event in run["trace"]["attempts"]:
                step = event["round"]
                prefix = [name, arm, step, event["decision"]]

                def emit(stage, n, body, op="", status="", prefix=prefix):
                    for line in body.splitlines():
                        if ("复核" in line or "多印" in line) and "JSON" not in line:
                            table.writerow([*prefix, stage, n, op, status, line])

                receipts = [
                    r for r in run["receipts"] if r["role"] == "optimizer" and r["step"] == step
                ]
                for row, call in zip(receipts, event["calls"], strict=True):
                    kind = call.get("source", call["stage"])
                    for edit in call.get("proposals", []):
                        emit(kind, row["n"], edit.get("content", ""), edit["op"])
                    for note in call.get("appendix_notes", []):
                        emit(kind + "-note", row["n"], note)
                cid = event["candidate_id"]
                for edit, status in zip(event["edits"], event["edit_statuses"], strict=True):
                    emit("selected", cid, edit.get("content", ""), edit["op"], status)
                    if status.startswith("skipped"):
                        emit("target", cid, edit.get("target", ""), edit["op"], status)
                body, _, appendix = run["versions"][str(cid)].partition("<!-- APPENDIX_START -->")
                emit("candidate", cid, body)
                emit("appendix", cid, appendix)
    return out.getvalue()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    data = render(json.loads(gzip.decompress((EVIDENCE / "receipts.json.gz").read_bytes())))
    dest = EVIDENCE / "review-clauses.tsv"
    if args.export:
        with dest.open("x", encoding="utf-8") as out:
            out.write(data)
    require(dest.read_text() == data, "evidence drift")


if __name__ == "__main__":
    main()
