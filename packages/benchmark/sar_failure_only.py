"""Replay only exact requests shared by SAR-01 and the official failure-only branch."""

import argparse
import asyncio
import json
import logging
import tempfile

from packages.benchmark import epoch_review, sar_diagnosis, sar_review, sar_study
from packages.benchmark.materials import digest, load
from packages.benchmark.skillopt_refund import require
from packages.loop_core.budget import ResourceBudgetExhausted

REPORT = sar_study.EVIDENCE.with_name("sar-failure-only.json")


class Fork(epoch_review.Replay):
    """Use only the same call from the same step, once. No provider fallback."""

    async def send(self, arm, role, allowed, request, send):
        data = json.loads(request.content)
        self.scope(data, role, allowed)
        system, user = [m["content"] for m in data["messages"]]
        require("## Successful Trajectories (" not in user, "success reflection requested")
        sha = digest(data)
        match = self.available.pop((self.round, role, sha), None)
        if match is None:
            require(role == "optimizer" and self.round == 1, "unexpected fork")
            require("## Failed Trajectories (" not in user, "failure evidence drift")
            self.boundary = {
                "stage": "lr_autonomous" if "update-size controller" in system else "merge",
                "request_sha256": sha,
            }
            raise ResourceBudgetExhausted("end_of_receipts")
        self.source.append(match)
        if "## Failed Trajectories (" in user:
            self.failures.append(match["n"])
        return await super().send(arm, role, allowed, request, send)


async def verify():
    archive = sar_diagnosis.training_archive()
    audit = load(sar_diagnosis.REPORT)
    results = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name, group in archive["results"].items():
            task = archive["plan"]["tasks"][name]
            for arm, sar in sar_study.ARMS.items():
                key = f"{name}-{arm}"
                original = group["search"][arm]
                m = sar_review.replay_meter(tmp, name, arm, task, original, Fork)
                m.available = {
                    (r["step"], r["role"], r["request_sha256"]): r
                    for r in m.source
                    if r["step"] <= 1
                }
                require(
                    len(m.available) == sum(r["step"] <= 1 for r in m.source), "ambiguous match"
                )
                m.source, m.failures, m.boundary = [], [], None
                # Keep the archived prompt header here so only failure_only changes.
                run = await sar_study.site.train(
                    m, "offline", single_epoch_sar=sar, failure_only=True
                )
                require(
                    run["stop"] == "budget_exhausted:end_of_receipts" and m.boundary, "missing fork"
                )
                require(
                    run["trace"]["failure_only"] and run["retained"] is None, "unexpected selection"
                )
                require(
                    run["trace"]["batches"] == original["trace"]["batches"][:2], "baseline drift"
                )
                calls = audit[key]["steps"][0]["edits"]["analysts"]
                expected = [c["receipt"] for c in calls if c["source"] == "failure"]
                skipped = [c["receipt"] for c in calls if c["source"] == "success"]
                matched = [r["n"] for r in m.source]
                require(
                    m.failures == expected
                    and expected
                    and skipped
                    and not set(skipped).intersection(matched),
                    "wrong branch",
                )
                results[key] = {
                    "matched_receipts": matched,
                    "failed_analysts": expected,
                    "skipped_success_analysts": skipped,
                    "first_new_request": m.boundary,
                }
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    result = asyncio.run(verify())
    if args.export:
        REPORT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    else:
        require(result == load(REPORT), "changed failure-only boundary")
    for k, v in result.items():
        print(
            k,
            len(v["matched_receipts"]),
            v["failed_analysts"],
            v["skipped_success_analysts"],
            v["first_new_request"]["stage"],
        )


if __name__ == "__main__":
    main()
