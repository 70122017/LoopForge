"""No live mode. Check task feedback against frozen cases and official analyst requests."""

import asyncio
import csv
import gzip
import io
import json
import logging
import re
import tempfile
from collections import Counter
from pathlib import Path

import httpx

from packages.benchmark import rewrite_study as trial
from packages.benchmark import sar_diagnosis, sar_review, sar_study
from packages.benchmark.grading_basis import GRADER, development_basis
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_review import reflection_reason

ROOT = trial.EVIDENCE.with_name("rewrite-04")
MARK = "判分依据："
CANARY = "PRIVATE_VALIDATION_LABEL_"
REASON = re.compile(r"^Failure reason: (json_wrong\[.*?\])(?:: (判分依据：.*))?$", re.MULTILINE)


def records():
    with gzip.open(ROOT / "receipts.json.gz") as f:
        data = json.load(f)
    return {
        name: (sar_study.training_task(task), data["results"][name]["search"])
        for name, task in data["plan"]["tasks"].items()
    }


def check_fields(task, basis):
    # Remove one key at a time. Neither reference nor fixture is changed.
    rows = []
    for key, case in task["cases"].items():
        if case["partition"] != "train":
            continue
        expected = case["expected_answer"]
        for field in json.loads(expected):
            value = json.loads(expected)
            del value[field]
            answer = canonical(value)
            require(
                GRADER.grade(answer, expected) == (0.0, "json_mismatch")
                and GRADER.wrong_fields(answer, expected) == [field],
                "field mismatch",
            )
            detail = basis(case["question"], expected, (field,))
            require(
                detail and detail.startswith(MARK) and len(detail.splitlines()) == 1,
                "missing reason",
            )
            rows.append((key, field, detail))
    require(len(rows) == 120, "not all development fields covered")
    return rows


class Probe(trial.Trial):
    """Record final HTTP payloads before the existing in-memory response stub."""

    def __init__(self, directory, task, arm):
        super().__init__(directory, task, arm, "mock", asyncio.Semaphore(24))
        self.payloads = []

    def simulate(self, request, idx):
        payload = json.loads(request.content)
        require(
            CANARY not in request.content.decode(), "validation answer crossed request boundary"
        )
        self.payloads.append(payload)
        response = super().simulate(request, idx)
        if idx and idx.startswith("D"):
            # Alternate which half fails. All examples must reach a failure analyst.
            obj = response.json()
            expected = self.p["cases"][idx]["expected_answer"]
            obj["choices"][0]["message"]["content"] = (
                "{}" if (int(idx[1:]) + self.round) % 2 else expected
            )
            return httpx.Response(200, request=request, json=obj)
        return response


def check_payload(payload, task, basis, enabled):
    system, user = [m["content"] for m in payload["messages"]]
    require(MARK not in system, "unexpected basis in system")
    if "## Failed Trajectories (" not in user:
        require(MARK not in user, "unexpected basis outside failure analysis")
        return []
    seen = []
    for i, text in re.findall(
        r"### Trajectory \d+ \(id=(\d+)\)\n(.*?)(?=### Trajectory |\Z)", user, re.DOTALL
    ):
        key = f"D{int(i) + 1:02}"
        case = task["cases"][key]
        require(
            case["partition"] == "train"
            and f"Task: {case['question']}\n" in text
            and f"#### Hidden Reference\n{case['expected_answer']}\n" in text,
            "trajectory mismatch",
        )
        matches = REASON.findall(text)
        require(len(matches) == 1, "missing or duplicated reason")
        reason, detail = matches[0]
        fields = tuple(json.loads(reason[len("json_wrong") :]))
        required = basis(case["question"], case["expected_answer"], fields) if enabled else ""
        require(detail == required and (not enabled or bool(detail)), "reason changed in transit")
        seen.append(key)
    require(seen and user.count(MARK) == len(seen) * int(enabled), "reason count")
    return seen


async def probe(tmp, name, arm, task, basis):
    cases = {k: dict(v) for k, v in task["cases"].items()}
    for k, v in cases.items():
        if v["partition"] == "validation":
            v["expected_answer"] = canonical({"only": CANARY + k})
    fixture = {**task, "cases": cases}
    counts = []
    baseline = []
    for enabled in (False, True):
        meter = Probe(tmp / name / arm / str(enabled), fixture, arm)
        run = await trial.train(meter, "offline", development_basis=basis if enabled else None)
        trace = run["trace"]
        require(trace["training_complete"] and len(trace["attempts"]) == 6, "short simulation")
        observed = Counter()
        normalized = []
        for row, payload in zip(run["receipts"], meter.payloads, strict=True):
            require(digest(payload) == row["request_sha256"], "out-of-order request")
            ids = check_payload(payload, fixture, basis, enabled)
            for key in ids:
                observed[row["step"], key] += 1
            msg = payload["messages"][1]
            msg["content"] = REASON.sub(r"Failure reason: \1", msg["content"])
            normalized.append(digest(payload))
        require(
            len(observed) == 72
            and len({k for n, k in observed}) == 24
            and all(observed[n, k] == 1 for n, k in observed),
            "missing simulated failure",
        )
        require(
            all(sum(v for (n, _), v in observed.items() if n == i) == 12 for i in range(1, 7)),
            "missing step",
        )
        for b in trace["batches"]:
            if b["partition"] == "validation":
                require("failures" not in b, "validation diagnostics")
            else:
                require(
                    all(("grading_basis" in f) == enabled for f in b["failures"]), "audit drift"
                )
        snapshot = (
            normalized,
            run["versions"],
            run["retained"],
            [b["scores"] for b in trace["batches"]],
            [(a["decision"], a.get("history_audit")) for a in trace["attempts"]],
        )
        if enabled:
            require(snapshot == baseline, "changed more than failure reason")
        else:
            baseline = snapshot
        counts.append(sum(observed.values()))
    return counts


class History(sar_diagnosis.TraceReplay):
    """Only replay the original requests. Capture a copy for offline formatting."""

    def __init__(self, *args):
        super().__init__(*args)
        self.originals = {}

    async def send(self, arm, role, allowed, request, send):
        n = self.source[len(self.rows)]["n"]
        response = await super().send(arm, role, allowed, request, send)
        if n in self.analysts and self.analysts[n][0] == "failure":
            self.originals[n] = json.loads(request.content)
        return response


def render_history(meter, run, task, basis, folder):
    """Rebuild only the analyst input. Do not feed changed prompts into archived training."""
    from types import SimpleNamespace

    from skillopt.gradient.reflect import fmt_minibatch_trajectories

    rows = iter(r for r in run["receipts"] if r["role"] == "target")
    batches = {}
    for batch in run["trace"]["batches"]:
        replies = {k: next(rows) for k in batch["execution_ids"]}
        if batch["partition"] == "train":
            batches[tuple(replies)] = (replies, batch["failures"])
    by_step = {}
    for a in run["trace"]["attempts"]:
        responses, failures = batches[tuple(a["development_execution_ids"])]
        by_step[a["round"]] = {
            responses[f["execution_id"]]["case"]: (responses[f["execution_id"]], f)
            for f in failures
        }
    sizes = []
    used = Counter()
    for n, payload in meter.originals.items():
        step = run["receipts"][n - 1]["step"]
        order = meter.analysts[n][1]
        before = []
        after = []
        for key in order:
            case = task["cases"][key]
            row, fact = by_step[step][key]
            expected = case["expected_answer"]
            require(
                GRADER.wrong_fields(row["content"], expected) == fact["wrong_fields"],
                "wrong fields",
            )
            tid = fact["task_id"]
            dest = folder / tid
            dest.mkdir(exist_ok=True)
            conversation = [
                {"role": "user", "content": case["question"]},
                {"role": "assistant", "content": row["content"]},
            ]
            (dest / "conversation.json").write_text(canonical(conversation), encoding="utf-8")
            item = {
                "id": tid,
                "task_description": case["question"],
                "task_type": "skill",
                "n_turns": 1,
                "reference_text": expected,
                "fail_reason": fact["fail_reason"],
            }
            before.append(item)
            reason = reflection_reason(dict(fact), SimpleNamespace(**case), basis)
            after.append({**item, "fail_reason": reason})
            used[step, key] += 1
        old = fmt_minibatch_trajectories(before, str(folder))
        new = fmt_minibatch_trajectories(after, str(folder))
        user = payload["messages"][1]["content"]
        require(user.count(old) == 1, "reconstructed analyst input differs")
        require(check_payload(payload, task, basis, False) == order, "original group drift")
        payload["messages"][1]["content"] = user.replace(old, new)
        require(check_payload(payload, task, basis, True) == order, "changed group")
        # Count JSON escapes in the wire budget too. Both versions use the same envelope.
        extra = len(canonical(new).encode()) - len(canonical(old).encode())
        sizes.append((step, n, len(order), extra))
    require(
        used == Counter((step, k) for step, group in by_step.items() for k in group),
        "incomplete history",
    )
    extra = sum(x[3] for x in sizes)
    # Screening estimate only. Use the study's UTF-8 input allowance, not mock token usage.
    require(run["tokens"] + extra <= meter.limits["max_tokens"], "history token allowance")
    require(run["peak_uncached_micro_cny"] + 2 * extra <= meter.cap, "history cost allowance")
    return {
        "steps": len(by_step),
        "receipts": len(meter.rows),
        "failures": used.total(),
        "groups": len(sizes),
        "extra_bytes": extra,
        "peak_extra_bytes": max(x[3] for x in sizes),
        "tokens_screen": run["tokens"] + extra,
        "micro_cny_screen": run["peak_uncached_micro_cny"] + 2 * extra,
        "inputs": sizes,
    }


async def history(tmp, name, arm, task, run, basis):
    meter = sar_review.replay_meter(tmp, name, arm, task, run, History)
    replayed = await trial.train(meter, "offline")
    require(len(meter.rows) == len(meter.source), "incomplete replay")
    for key in ("trace", "versions", "retained", "stop", "tokens", "peak_uncached_micro_cny"):
        require(digest(replayed[key]) == digest(run[key]), "historical replay drift")
    with tempfile.TemporaryDirectory() as directory:
        return render_history(meter, run, task, basis, Path(directory))


async def review():
    report = {}
    table = io.StringIO()
    writer = csv.writer(table, delimiter="\t", lineterminator="\n")
    writer.writerow(["业务", "开发题", "模拟缺失字段", "官方失败反馈的判分依据"])
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        for name, (task, runs) in records().items():
            basis = development_basis(name, task["cases"])
            rows = check_fields(task, basis)
            writer.writerows([name, *row] for row in rows)
            report[name] = {}
            for arm in trial.ARMS:
                result = await history(tmp / "history", name, arm, task, runs[arm], basis)
                result["mock_off_on"] = await probe(tmp / "mock", name, arm, task, basis)
                report[name][arm] = result
    return report, table.getvalue()


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--export", action="store_true", help="create the two offline evidence files"
    )
    args = parser.parse_args()
    logging.disable(logging.INFO)
    report, table = asyncio.run(review())
    for ext, data in (
        ("json", json.dumps(report, ensure_ascii=False, indent=2) + "\n"),
        ("tsv", table),
    ):
        file = ROOT.with_name(f"development-basis.{ext}")
        if args.export:
            with file.open("x", encoding="utf-8") as out:
                out.write(data)
        else:
            require(file.read_bytes() == data.encode(), "evidence changed: " + file.name)
    print("Offline review complete", len(table.splitlines()) - 1, "field checks")


if __name__ == "__main__":
    main()
