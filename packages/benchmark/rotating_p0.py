"""No-network replay of the original protocol and separate v2 input previews."""

import asyncio
import gzip
import json
import logging
import tempfile
from collections import defaultdict
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import httpx

from packages.benchmark import rotating_review as review
from packages.benchmark import rotating_study as study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.optimizers.skillopt_combination import render_feedback
from packages.optimizers.skillopt_decisions import decision_context
from packages.optimizers.skillopt_retention import sha

ARCHIVE = study.ARCHIVE
bridge = study.prior.bridge


class ChangedRequest(BaseException):
    """Stop the new protocol before the first different request is answered."""


class Replay(study.Meter):
    def simulate(self, request, idx):
        n = len(self.rows)
        data = json.loads(request.content)
        receipt = self.saved[n - 1]
        if digest(data) != receipt["request_sha256"]:
            if (
                self.preview
                and receipt["role"] == "optimizer"
                and "tested_edits" in data["messages"][-1]["content"]
            ):
                raise ChangedRequest(n)
            raise AssertionError(f"{self.label} unexpected change at {n}")
        require(idx == receipt["case"], "case drift")
        return study.prior.print_probe.response(request, receipt)


async def deny(*args, **kwargs):
    raise AssertionError("network disabled")


def legacy_feedback(review, current):
    return render_feedback({k: v for k, v in review.items() if k != "selected_trials"}, current)


async def replay(path, n, task, arm, original, preview):
    meter = Replay(path / n / arm, study.training(task, arm), arm, "mock", asyncio.Semaphore(20))
    meter.saved = original["receipts"]
    meter.preview = preview
    views = defaultdict(dict)

    def historical(step, stage, sar, *, parent):
        # Rebuild v2 evidence on this recorded state only. Never send this text.
        new = decision_context(deepcopy(step), stage, sar, parent=parent)
        views[step["round"]][stage] = json.loads(new.splitlines()[-1])
        old = {k: v for k, v in step.items() if k != "repair_context"}
        old["decision_inputs"] = step.setdefault("decision_inputs", [])
        return decision_context(old, stage, sar)

    with ExitStack() as stack:
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", deny))
        stack.enter_context(
            patch.object(bridge, "ProposalTrials", study.prior.parallel_probes(meter))
        )
        if not preview:
            stack.enter_context(patch.object(bridge, "decision_context", historical))
            stack.enter_context(patch.object(bridge, "render_feedback", legacy_feedback))
        try:
            result = await study.train(meter, "offline")
        except ChangedRequest as exc:
            require(preview and all(meter.rows[:-1]) and meter.rows[-1] is None, "unexpected stop")
            return exc.args[0]
    require(not preview and len(meter.rows) == len(meter.saved), "incomplete protocol")
    require(study.check(n, arm, result) == study.check(n, arm, original), "gate drift")
    require(result["versions"] == original["versions"], "different candidate bodies")
    return result, views


def inspect(task, arm, original, result, views, reference):
    ids = {
        f"D{i}": k for i, k in enumerate(study.training(task, arm)["cases"], 1) if k.startswith("D")
    }
    allowed = set()
    reports = []
    for step, old, expected in zip(
        result["trace"]["attempts"], original["trace"]["attempts"], reference, strict=True
    ):
        idx = step["round"]
        require(
            all(
                step[k] == old[k]
                for k in (
                    "decision",
                    "upstream_action",
                    "parent_version_id",
                    "candidate_id",
                    "ranking",
                    "selected_suggestions",
                )
            ),
            "decision changed",
        )
        keys = step["verification"]["trial_keys"]
        allowed.update(ids[k] for k in keys)
        v = views[idx]
        require(
            set(v) == {"analyst", "merge", "lr_autonomous", "ranking", "rewrite"}, "missing stage"
        )
        for facts in v.values():
            text = json.dumps(facts, ensure_ascii=False)
            require(
                not any(
                    c["question"] in text for k, c in task["cases"].items() if k not in allowed
                ),
                "out of scope question",
            )
            if idx > 1:
                require(
                    facts["development_history"] == v["rewrite"]["development_history"],
                    "different history",
                )
                history = facts["development_history"]
                require(
                    history["previous_selection"]
                    == original["trace"]["attempts"][idx - 2]["combination_review"]["selection"],
                    "stale selection",
                )
                for key, example in history["examples"].items():
                    case = task["cases"][ids[key]]
                    require(
                        ids[key] in allowed
                        and example["question"] == case["question"]
                        and example["reference"] == case["expected_answer"],
                        "case or reference drift",
                    )
        rewrite = v["rewrite"]["tested_edits"]
        require(rewrite["parent_sha256"] == step["rewrite"]["parent_sha256"], "parent mismatch")
        require(
            [r["index"] for r in rewrite["items"]] == expected["selected"]
            and all(r["diff"] for r in rewrite["items"]),
            "missing diff",
        )
        for item in rewrite["items"]:
            v1 = old["verification"]
            source = v1["pool_evidence"][item["index"]]
            trial = v1[source["source"]][source["trial"] - 1]
            require(
                item["draft_sha256"] == sha(trial["draft"])
                and item["net"] == trial["development"]["net"],
                "wrong trial",
            )
        history = v["rewrite"].get("development_history", {})
        outcome = step["combination_review"]["selected_trials"]

        def names(pairs):
            return sorted({ids[k] + field for k, field in pairs})

        missed = names(p for row in outcome["items"] for p in row["not_preserved"])
        unseen = names(outcome["new_losses"])
        require(
            missed == expected["not_preserved"] and unseen == expected["unseen_in_selected_trials"],
            "effect drift",
        )
        require(
            outcome["combination_sha256"] == step["rewrite"]["candidate_sha256"], "final mismatch"
        )
        missing = names(
            (k, f) for k, fields in history.get("repairs_missing", {}).items() for f in fields
        )
        if arm == "B":
            require(missing == expected["prior_repairs_missing_on_entry"], "entry drift")
        reports.append(
            {
                "round": idx,
                "decision": step["decision"],
                "selected": expected["selected"],
                "rewrite_extra_chars": len(
                    json.dumps(rewrite, ensure_ascii=False, separators=(",", ":"))
                ),
                "history_examples": sorted(ids[k] for k in history.get("examples", {})),
                "unobserved": sorted(ids[k] for k in history.get("unobserved", [])),
                "entry_missing": missing,
                "lost_on_entry": names(
                    (k, f) for k, fields in history.get("lost_on_entry", {}).items() for f in fields
                ),
                "not_preserved": missed,
                "new_losses": unseen,
                "conflicts": sorted(ids[k] for k in rewrite["conflicts"]),
                "stages": sorted(v),
            }
        )
    return reports


async def audit():
    record = json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
    require(review.assess(record) == load(ARCHIVE / "summary.json"), "original audit mismatch")
    baseline = load(ARCHIVE / "retention.json")
    report = {"network_requests": 0, "paths": {}}
    with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        for n, task in record["plan"]["tasks"].items():
            for a in "AB":
                original = record["results"][n][a]
                result, views = await replay(Path(tmp) / "legacy", n, task, a, original, False)
                rows = inspect(task, a, original, result, views, baseline[n][a])
                stop = await replay(Path(tmp) / "v2", n, task, a, original, True)
                report["paths"][n + a] = {
                    "old_matches": len(original["receipts"]),
                    "first_changed": stop,
                    "snapshots": rows,
                }
    return report


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    report = asyncio.run(audit())
    require(report == load(ARCHIVE / "retention-v2.json"), "offline evidence drift")
    print("16 rounds verified. No network requests.")
