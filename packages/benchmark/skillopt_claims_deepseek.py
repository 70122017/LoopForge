"""One DeepSeek-only claims search. Preview and replay never read a credential."""

import argparse
import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path
from typing import ClassVar

import httpx

from packages.benchmark import skillopt_claims as claims
from packages.benchmark.finqa_g02_search import ENDPOINT, GuardedTransport, StopSearch
from packages.benchmark.materials import canonical, digest, load, unique_object
from packages.benchmark.skillopt_refund import MODEL, RefundMeter, require
from packages.loop_core.llm_client import LLMClient

OUT = claims.ROOT / "benchmark_runs/skillopt-claims-deepseek-01"
ARCHIVE = claims.ARCHIVE.with_name("skillopt-claims-deepseek.json")
RESUMED = ARCHIVE.with_name("skillopt-claims-deepseek-resumed.json")
RESUMED_OUT = OUT.with_name("skillopt-claims-deepseek-resumed")
AUTONOMOUS = ARCHIVE.with_name("skillopt-claims-autonomous.json")
AUTONOMOUS_OUT = OUT.with_name("skillopt-claims-autonomous-01")
FIRST_RUN = "fe5dd8712e139083895a9289d968a1a74315862c5da348084e9688aae02816b3"
UNSAFE = re.compile(r"/Users/|/private/|Bearer |\bsk-[A-Za-z0-9_-]{12,}")


def protocol(*, resume=False, autonomous=False):
    plan = {
        **claims.task(),
        "model": MODEL,
        "endpoint": ENDPOINT,
        "temperature": 0.7,
        "target_temperature": 0.0,
        "generation_caps": {"target": 192, "optimizer": 2304},
        "seed_number": None,
        "max_micro_cny": 500_000,
    }
    if autonomous:
        require(not resume, "autonomous search always starts from scratch")
        plan.update(
            lr_control_mode="autonomous",
            observe_second_round=True,
            limits={
                **claims.LIMITS,
                "max_rounds": 2,
                "max_target_calls": 72,
                "max_optimizer_calls": 16,
            },
            rule="Official autonomous update count. Preserve correct answers and field checks. Require strict validation gain.",
            max_micro_cny=300_000,
        )
    if resume:
        plan.update(resume_from=FIRST_RUN, recovery="close_single_outer_object_at_eof")
    return plan


def close_outer_object(text):
    """Only accept a complete JSON object missing its final right brace."""
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        if exc.pos == len(text) and exc.msg == "Expecting ',' delimiter":
            try:
                value = json.loads(text + "}", object_pairs_hook=unique_object)
            except ValueError:
                return None
            if isinstance(value, dict):
                return value
    return None


class ClaimsMeter(RefundMeter):
    """Use the refund trial's live cost reservations and exact-request replay."""

    per_arm: ClassVar[dict[str, int]] = {
        role: claims.LIMITS[f"max_{role}_calls"] for role in ("target", "optimizer")
    }
    limit_calls = sum(per_arm.values())
    model_config: ClassVar[dict] = {
        "model_name": MODEL,
        "api_base": ENDPOINT.rsplit("/chat/", 1)[0],
        "json_output": True,
        "thinking_disabled": True,
    }

    def __init__(self, directory, plan, *, key=None, replay=None):
        require((key is None) != (replay is None), "choose live or replay")
        self.prefix_length = 0
        self.recovered = []
        if plan.get("resume_from"):
            first = load(ARCHIVE)
            require(digest(first) == FIRST_RUN and first["plan"] == protocol(), "changed source")
            prefix = first["receipts"]
            self.prefix_length = len(prefix)
            if replay is None:
                replay = prefix
            require(replay[: self.prefix_length] == prefix, "changed receipts")
        super().__init__(directory, replay)
        self.plan = plan
        self.per_arm = {
            role: plan["limits"][f"max_{role}_calls"] for role in ("target", "optimizer")
        }
        self.limit_calls = sum(self.per_arm.values())
        self.limit_micro_cny = plan["max_micro_cny"]
        self.key = key
        self.questions = {c["question"]: c["id"] for c in plan["cases"]}

    def editor_factory(self, config):
        meter = self

        class ResumeEditor(LLMClient):
            async def chat(self, messages, **kwargs):
                reply = await super().chat(messages, **kwargs)
                if (
                    len(meter.receipts) == meter.prefix_length
                    and reply.parsed is None
                    and reply.finish_reason == "stop"
                    and kwargs["tag"] == "skillopt_analyst"
                ):
                    reply.parsed = close_outer_object(reply.content)
                    require(reply.parsed is not None, "cannot recover the incomplete JSON")
                    meter.recovered.append(len(meter.receipts))
                return reply

        return ResumeEditor(config) if self.prefix_length else LLMClient(config)

    def client(self, role):
        return httpx.AsyncClient(
            transport=GuardedTransport(self, "claims", role, set(self.questions)),
            headers={"Authorization": "Bearer " + self.key} if self.key else {},
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(180, connect=15),
        )

    def check_scope(self, arm, role, allowed, data):
        messages = data["messages"]
        plan = self.plan
        require(
            arm == "claims"
            and [m["role"] for m in messages] == ["system", "user"]
            and data["temperature"]
            == plan["target_temperature" if role == "target" else "temperature"]
            and data["max_tokens"] == plan["generation_caps"][role]
            and data["response_format"] == {"type": "json_object"}
            and "seed" not in data
            and not UNSAFE.search(canonical(data)),
            "unexpected request content",
        )
        system, user = [m["content"] for m in messages]
        if role == "target":
            require(
                user in allowed
                and user in self.questions
                and all(text in system for text in plan["protected"])
                and ("## 输出格式" + plan["seed"].partition("## 输出格式")[2]).rstrip() in system,
                "unexpected task or contract",
            )
        else:
            require(
                all(text in user for text in plan["protected"])
                and not any(
                    question in system or question in user
                    for question, label in self.questions.items()
                    if label.startswith("V")
                ),
                "out-of-scope optimizer context",
            )
        return arm

    async def send(self, arm, role, allowed, request, send):
        if self.key and self.prefix_length and len(self.receipts) == self.prefix_length:
            require(self.recovered == [self.prefix_length], "missing verified recovery")
            require(self.receipts == self.replay, "prefix diverged")
            self.replay = None
        response = await super().send(arm, role, allowed, request, send)
        case = None
        if role == "target":
            case = self.questions[json.loads(request.content)["messages"][1]["content"]]
        step = 0 if len(self.receipts) <= len(self.questions) else self.run.current_round
        self.receipts[-1].update(case=case, round=step)
        return response


async def conduct(
    directory, *, key=None, replay=None, resume=False, autonomous=False, historical_replay=False
):
    plan = protocol(resume=resume, autonomous=autonomous)
    meter = ClaimsMeter(directory, plan, key=key, replay=replay)
    record = await claims.run_trial(plan, meter, historical_replay=historical_replay)
    require(meter.calls.total() == len(record["receipts"]), "incomplete billing ledger")
    record["peak_uncached_micro_cny"] = meter.used
    if resume:
        record["recovered_optimizer_calls"] = meter.recovered
    return record


async def review(record):
    resume = "resume_from" in record["plan"]
    autonomous = record["plan"].get("lr_control_mode") == "autonomous"
    historical = record["result"]["trace"]["review_protocol"] == "paired_patch_v1"
    require(not (historical and autonomous), "wrong trainer mode")
    require(record["plan"] == protocol(resume=resume, autonomous=autonomous), "changed protocol")
    with tempfile.TemporaryDirectory() as tmp:
        recovered = await conduct(
            Path(tmp),
            replay=record["receipts"],
            resume=resume,
            autonomous=autonomous,
            historical_replay=historical,
        )
    require(digest(record) == digest(recovered), "replay mismatch")
    return recovered["rounds"]


async def main(args):
    plan = protocol(resume=args.resume, autonomous=args.autonomous)
    archive, out = (RESUMED, RESUMED_OUT) if args.resume else (ARCHIVE, OUT)
    if args.autonomous:
        archive, out = AUTONOMOUS, AUTONOMOUS_OUT
    if args.review:
        record = load(archive)
    elif args.live:
        require(args.autonomous, "archived protocols are replay-only, use --autonomous")
        require(
            args.live == digest(plan) and not out.exists() and not archive.exists(),
            "plan changed or already attempted",
        )
        from dotenv import dotenv_values

        key = (
            dotenv_values(claims.ROOT / ".env", interpolate=False).get(
                "LOOPFORGE_GEPA_MODEL_API_KEY"
            )
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing project key",
        )
        out.mkdir(mode=0o700, parents=True, exist_ok=False)
        claims.save(out / "plan.json", plan)
        record = await conduct(out, key=key, autonomous=True)
        require(
            key not in canonical(record) and not UNSAFE.search(canonical(record)), "unsafe archive"
        )
        claims.save(out / "result.json", record)
    else:
        limits = plan["limits"]
        print(
            "Offline preview",
            digest(plan),
            MODEL,
            limits["max_optimizer_calls"] + limits["max_target_calls"],
            "max requests",
            plan["max_micro_cny"] / 1e6,
            "CNY",
        )
        return
    print("Verifying with offline replay", flush=True)
    rows = await review(record)
    if args.live:
        archive.parent.mkdir(parents=True, exist_ok=True)
        claims.save(archive, record)
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    print(record["result"]["stop"], record["peak_uncached_micro_cny"] / 1e6, "peak uncached CNY")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(allow_abbrev=False)
    cli.add_argument("--resume", action="store_true")
    cli.add_argument("--autonomous", action="store_true")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true")
    mode.add_argument("--live", metavar="PLAN_SHA256")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(main(cli.parse_args()))
    except StopSearch as exc:
        raise SystemExit(str(exc)) from None
