"""Restore the first three SkillOpt steps from site #36, then follow only the official gate."""

import argparse
import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path

import httpx

from packages.benchmark import skillopt_claims as runner
from packages.benchmark import skillopt_service as service
from packages.benchmark.materials import canonical, digest, load
from packages.benchmark.skillopt_claims_deepseek import UNSAFE, ClaimsMeter
from packages.benchmark.skillopt_refund import MODEL, require, write
from packages.loop_core.llm_client import LLMClient
from packages.optimizers import check_skillopt

ARCHIVE = service.ARCHIVE.with_name("skillopt-service-official.json")
OUT = service.OUT.with_name("skillopt-service-official-01")
SOURCE_SHA = "4fee586442c123d5c04890f15762623529952cf82aa62e811a93bae7e683c1b2"
PREFIX = 149
OFFICIAL_SHA = "5a07bac2e6f503480f971c7b1c2f9cd50f1ae8fab79285fca3e4afab39a1b10c"


def history():
    source = load(service.ARCHIVE)
    require(digest(source) == SOURCE_SHA, "site archive changed")
    trace = source["report"]["candidate_comparison"]["search"]
    steps = trace["attempts"][:3]
    require(
        [a["upstream_action"] for a in steps] == ["reject", "accept_new_best", "accept_new_best"],
        "gate mismatch",
    )
    return (
        source["plan"]["body"],
        source["receipts"][:PREFIX],
        source["versions"][str(steps[-1]["candidate_id"])],
    )


def protocol():
    body, rows, third = history()
    cases = []
    for partition, label in (("train", "D"), ("validation", "V")):
        block = [r for r in body["test_cases"] if r["partition"] == partition]
        cases.extend({**r, "id": f"{label}{i:02d}"} for i, r in enumerate(block, 1))
    sunk = sum(2 * r["input"] + 8 * r["output"] for r in rows)
    return {
        "source_sha256": SOURCE_SHA,
        "prefix_sha256": digest(rows),
        "third_sha256": digest(third),
        "replay_calls": PREFIX,
        "replay_micro_cny": sunk,
        "max_micro_cny": sunk + 1_000_000,
        "task_name": "售后受理台 · 官方选稿续跑",
        "model": MODEL,
        "temperature": 0.7,
        "target_temperature": 0.0,
        "generation_caps": {"optimizer": 4096, "target": 192},
        "seed_number": None,
        "seed": body["prompt_content"],
        "goal": body["optimization_goal"],
        "protected": body["optimizer"]["protected_text"],
        "cases": cases,
        "official_gate": True,
        # Same first three minibatches as the original four-step epoch (seed 0).
        "replay_reflection_seeds": [2, 1, 3],
        "limits": {
            "max_rounds": 6,
            "max_candidates_per_round": 1,
            "max_target_calls": 128 + 96,
            "max_optimizer_calls": 21 + 30,
            "max_tokens": 800000,
            "max_seconds": 2400,
        },
    }


class VerifiedPrefix(Exception):
    """Offline preview terminates immediately before the first new request."""


class Continuation(ClaimsMeter):
    def __init__(self, directory, p, *, key=None, replay=None):
        _, self.prefix, self.third = history()
        self.preview = key is None and replay is None
        super().__init__(
            directory, p, key=key, replay=None if key else self.prefix + (replay or [])
        )
        if key:
            self.replay = self.prefix

    def editor_factory(self, config):
        meter = self

        class RestoreHeader(LLMClient):
            async def chat(self, messages, **kwargs):
                # Only the recorded second-step analyst saw the old site's rejection
                # notice. Restore that empty notice offline, then verify the full hash.
                if meter.run.current_round == 2 and kwargs["tag"] == "skillopt_analyst":
                    require(
                        meter.replay is not None and len(meter.receipts) < PREFIX, "replay only"
                    )
                    header, text = messages[1]["content"].split("\n\n", 1)
                    context = json.loads(header)
                    require(context["previous_rejection"] is None, "unexpected feedback")
                    context["previous_rejection"] = {
                        "round": 1,
                        "selection": "rejected",
                        "counterexamples": [],
                        "unfixed_development": [],
                    }
                    messages[1]["content"] = json.dumps(context, ensure_ascii=False) + "\n\n" + text
                return await super().chat(messages, **kwargs)

        return RestoreHeader(config)

    async def send(self, arm, role, allowed, request, send):
        n = len(self.receipts)
        messages = json.loads(request.content)["messages"]
        if n == PREFIX:
            text = messages[1]["content"]
            require(
                self.run.current_round == 4
                and role == "optimizer"
                and self.used == self.plan["replay_micro_cny"]
                and self.third in text
                and "### Step 3 — ACCEPT_NEW_BEST" in text
                and "### Step 1 — REJECT" in text
                and "### Step 2 — ACCEPT_NEW_BEST" in text
                and json.loads(text.splitlines()[0])["previous_rejection"] is None,
                "wrong continuation",
            )
            if self.preview:
                raise VerifiedPrefix
            if self.key:
                self.replay = None
        if n < PREFIX:
            require(messages == self.prefix[n]["messages"], f"prefix mismatch at {n + 1}")
        response = await super().send(arm, role, allowed, request, send)
        if n >= PREFIX:
            self.receipts[-1]["messages"] = messages
        return response


async def conduct(directory, p, *, key=None, replay=None):
    check_skillopt()
    meter = Continuation(directory, p, key=key, replay=replay)
    result = await runner.run_trial(p, meter)
    steps = result["result"]["trace"]["attempts"]
    require(
        steps[2]["decision"] == "accepted"
        and not steps[2]["site_regression_passed"]
        and steps[3]["parent_candidate_id"] == steps[2]["candidate_id"]
        and result["result"]["versions"]["3"] == meter.third,
        "third draft was not inherited",
    )
    for step in steps:
        if "upstream_action" in step:
            require(
                (step["decision"] == "accepted")
                == (step["upstream_action"] in {"accept", "accept_new_best"}),
                "gate override",
            )
    result["receipts"] = meter.receipts[PREFIX:]
    result["new_micro_cny"] = meter.used - p["replay_micro_cny"]
    return result


async def preview(p):
    with tempfile.TemporaryDirectory() as tmp:
        try:
            await conduct(Path(tmp), p)
        except VerifiedPrefix:
            print("Verified site receipts 1–149, third draft and accepted history.", digest(p))
            return
    raise ValueError("did not reach continuation")


async def review():
    record = load(ARCHIVE)
    with tempfile.TemporaryDirectory() as tmp:
        replay = await conduct(Path(tmp), protocol(), replay=record["receipts"])
    require(digest(replay) == digest(record), "archive mismatch")


class EvidenceReplay(Continuation):
    """Exercise today's bridge on frozen responses. No live transport or new receipts."""

    def __init__(self, directory, p, record):
        super().__init__(directory, p, replay=record["receipts"])
        self.changed = []
        self.failures = {}

    def client(self, role):
        def reply(request):
            n = len(self.receipts)
            row = self.replay[n]
            data = json.loads(request.content)
            require(row["role"] == role and row["n"] == n + 1, "call order changed")
            self.check_scope("claims", role, set(self.questions), data)
            if digest(data) != row["request_sha256"]:
                require(role == "optimizer", "target request changed")
                user = data["messages"][1]["content"]
                original = row["messages"][1]["content"]

                # Only failure headers and the upstream history lines derived
                # from them may differ. Preserve every other byte for hashing.
                def without_evidence(text):
                    return re.sub(
                        r'(?m)^(?:Failure reason: .+|  - ".*" \(×\d+, tasks: [0-9, ]+\))(?:\n|\Z)',
                        "",
                        text,
                    )

                require(
                    without_evidence(user) == without_evidence(original), f"prompt drift {n + 1}"
                )
                data["messages"][1]["content"] = original
                require(digest(data) == row["request_sha256"], "optimizer settings changed")
                self.changed.append(n + 1)
                if "## Failed Trajectories" in user:
                    observed = re.findall(
                        r"### Trajectory \d+ \(id=(\d+)\)\nTask: [^\n]*\nTask type: skill\n"
                        r"Failure reason: (.+)\nSteps: 1",
                        user,
                    )
                    self.failures[self.run.current_round] = sorted(observed)
            self.receipts.append({**row, "round": self.run.current_round})
            return httpx.Response(
                200,
                json={
                    "model": row["model"],
                    "choices": [{"message": {"content": row["content"]}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": row["input"], "completion_tokens": row["output"]},
                },
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False)


async def audit():
    """Compare the new evidence path against the exact six-round replay, never a new score."""
    record = load(ARCHIVE)
    require(digest(record) == OFFICIAL_SHA, "official continuation changed")
    await review()
    p = protocol()
    with tempfile.TemporaryDirectory() as tmp:
        meter = EvidenceReplay(Path(tmp), p, record)
        replay = await runner.run_trial(p, meter, archived_evidence=False)
    require(len(meter.receipts) == len(meter.replay) == 266, "incomplete replay")
    current, archived = replay["result"], record["result"]
    require(current["versions"] == archived["versions"], "candidate drift")
    require(current["selected"] == archived["selected"] == 3, "selection drift")
    require(current["stop"] == archived["stop"], "stop reason changed")
    trace = current["trace"]
    optimizer_rows = iter(r for r in meter.receipts if r["role"] == "optimizer")
    parents = {}
    for batch, old in zip(trace["batches"], archived["trace"]["batches"], strict=True):
        require({k: v for k, v in batch.items() if k != "failures"} == old, "score drift")
        if batch["partition"] == "train":
            parents[batch["candidate_id"]] = batch["failures"]
        else:
            require("failures" not in batch, "validation evidence leaked")
    for step, old in zip(trace["attempts"], archived["trace"]["attempts"], strict=True):
        for key in (
            "parent_candidate_id",
            "decision",
            "upstream_action",
            "edit_statuses",
            "merged_edits",
            "edits",
            "lr_decision",
            "development",
            "validation",
        ):
            require(step[key] == old[key], f"trace drift: {key}")
        facts = parents[step["parent_candidate_id"]]
        require(
            sorted((f["task_id"], f["fail_reason"]) for f in facts)
            == meter.failures.get(step["round"]),
            "missing or misassigned failure reason",
        )
        ranked = step["ranking"]
        for call in step["calls"]:
            receipt = next(optimizer_rows)
            if call["stage"] in {"merge", "ranking"}:
                require(receipt["n"] not in meter.changed, "merge or ranking input changed")
            if call["stage"] == "ranking":
                require(ranked["details"] == json.loads(receipt["content"]), "ranking drift")
        require(
            [step["merged_edits"][i] for i in ranked["selected_indices"]] == step["edits"],
            "selected edits differ from pool",
        )
        if step["round"] < 6:
            check = step["history_audit"]
            require(
                not check["missing_groups"]
                and all(g["status"] != "group_mismatch" for g in check["patterns"]),
                "history membership drift",
            )
    require(next(optimizer_rows, None) is None, "unmatched optimizer receipt")
    return trace, meter.changed


async def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live")
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--audit", action="store_true")
    args = parser.parse_args()
    if args.audit:
        print("仅离线复核，下面的用量与费用来自历史回执。")
        trace, changed = await audit()
        print(
            f"原样重放 266 条通过。固定旧回复检查新接入，{len(changed)} 条输入变化，编号 {changed}"
        )
        for step in trace["attempts"]:
            history = step.get("history_audit", {})
            groups = history.get("patterns", [])
            print(
                f"第 {step['round']} 轮，选中 {step['ranking']['selected_indices']}，"
                f"官方 {step['upstream_action']}，"
                + (f"下一轮读到 {len(groups)} 组历史" if history else "无后续轮次")
            )
            for group in groups:
                print(
                    " ",
                    group["grader_key"],
                    group["task_ids"],
                    group["status"],
                    "模型报告题数",
                    group["reported_count"],
                )
        print("新增模型请求 0。固定回复只验证接入，不估计提分。")
        return
    if args.review:
        await review()
        return
    p = protocol()
    await preview(p)
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "plan changed or already attempted",
        )
        key = (
            dotenv_values(service.ROOT / ".env", interpolate=False).get(
                "LOOPFORGE_GEPA_MODEL_API_KEY"
            )
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project key",
        )
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(OUT / "plan.json", p)
        record = await conduct(OUT, p, key=key)
        require(
            key not in canonical(record) and not UNSAFE.search(canonical(record)), "unsafe archive"
        )
        write(OUT / "result.json", record)
        write(ARCHIVE, record)
        print("Selected", record["result"]["selected"], "new requests", len(record["receipts"]))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
