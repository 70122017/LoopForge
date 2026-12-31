"""One supervised, sequential G02 search cohort. No acceptance entry point."""

import argparse
import asyncio
import json
import logging
from collections import Counter
from pathlib import Path
from typing import ClassVar

import httpx

from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
from packages.benchmark import finqa_g02 as exp
from packages.benchmark.materials import canonical, digest
from packages.loop_core.llm_client import LLMClient
from packages.loop_core.runtime_secrets import clear_run_secrets

ENDPOINT = "https://api.deepseek.com/chat/completions"
OUT = exp.pilot.ROOT / "benchmark_runs/finqa-g02-search-01"
SETTINGS = "4c03bc7258bb42c898a8f625f4ac861afc971ddfadaabb3de0b6a1308f50ac7c"
LIMIT_MICRO_CNY = 5_000_000
LIMIT_CALLS = 570


class StopSearch(Exception):
    """Propagate through the adapter: never turn a billing or scope error into a score."""


class Meter:
    """One consumer at a time; reserve peak, uncached cost before every HTTP attempt."""

    limit_calls = LIMIT_CALLS
    limit_micro_cny = LIMIT_MICRO_CNY
    per_arm: ClassVar[dict[str, int]] = {
        "target": exp.SEARCH["max_target_calls"],
        "optimizer": exp.SEARCH["max_optimizer_calls"],
    }

    def check_scope(self, arm, role, allowed, data):
        if arm not in exp.ARMS or role not in self.per_arm:
            raise StopSearch("unexpected search arm or role")
        if role == "target" and data["messages"][1]["content"] not in allowed:
            raise StopSearch("target outside reviewed development and validation")
        return arm

    def __init__(self, directory: Path):
        self.directory = directory
        self.used = 0
        self.calls = Counter()
        self.mutex = asyncio.Lock()
        self.stopped = False

    async def send(self, arm, role, allowed, request, send):
        async with self.mutex:
            if self.stopped:
                raise StopSearch("cohort already stopped")
            self.stopped = True
            data = json.loads(request.content)
            limit = data.get("max_tokens")
            if (
                str(request.url) != ENDPOINT
                or request.method != "POST"
                or data.get("model") != "deepseek-flash"
                or data.get("thinking") != {"type": "disabled"}
                or set(data)
                - {
                    "messages",
                    "model",
                    "temperature",
                    "max_tokens",
                    "seed",
                    "thinking",
                    "response_format",
                }
                or type(limit) is not int
                or not 1 <= limit <= 4096
                or role not in {"target", "optimizer"}
            ):
                raise StopSearch("request outside approved model or endpoint")
            messages = data["messages"]
            if role == "target" and (
                [m["role"] for m in messages] != ["system", "user"]
                or limit != 192
                or data["temperature"] != 0
                or data.get("response_format") != {"type": "json_object"}
            ):
                raise StopSearch("invalid target output contract")
            arm = self.check_scope(arm, role, allowed, data)
            # UTF-8 bytes bound the text token count conservatively. Allow extra
            # room for message templates. No cache or off-peak discount assumed.
            input_bound = len(request.content) + 1024 + 128 * len(messages)
            reserve = 2 * input_bound + 8 * limit
            n = self.calls.total() + 1
            if (
                n > self.limit_calls
                or self.calls[arm, role] >= self.per_arm[role]
                or self.used + reserve > self.limit_micro_cny
            ):
                raise StopSearch("request or CNY budget would be exceeded")
            self.used += reserve
            self.calls[arm, role] += 1
            row = {
                "n": n,
                "arm": arm,
                "role": role,
                "request_sha256": digest(data),
                "reserved_micro_cny": reserve,
            }
            with (self.directory / f"attempt-{n:03}.json").open("x") as fp:
                fp.write(canonical(row))
            try:
                response = await send(request)
                if response.status_code != 200:
                    await response.aclose()
                    raise StopSearch(f"provider HTTP {response.status_code}")
                await response.aread()
                result = response.json()
                usage = result["usage"]
                inp, out = usage["prompt_tokens"], usage["completion_tokens"]
                hit = usage.get("prompt_cache_hit_tokens", 0)
                if (
                    any(type(x) is not int for x in (inp, out, hit))
                    or not 0 <= hit <= inp
                    or not 0 < inp <= input_bound
                    or not 0 < out <= limit
                    or result["choices"][0]["finish_reason"] != "stop"
                    or not isinstance(result["choices"][0]["message"]["content"], str)
                ):
                    raise StopSearch("invalid usage or incomplete response")
                cost = 2 * inp + 8 * out
                self.used += cost - reserve
                row.update(
                    input=inp,
                    output=out,
                    cached=hit,
                    cost_micro_cny=cost,
                    cumulative_micro_cny=self.used,
                    model=result.get("model"),
                )
                with (self.directory / "usage.jsonl").open("a") as fp:
                    fp.write(canonical(row) + "\n")
                if n % 10 == 0 or role == "optimizer":
                    print(arm, role, n, "peak uncached CNY", self.used / 1e6, flush=True)
                self.stopped = False
                return response
            except StopSearch:
                raise
            except (httpx.HTTPError, ValueError, TypeError, LookupError, OSError) as exc:
                raise StopSearch(f"no confirmed receipt: {type(exc).__name__}") from None


class GuardedTransport(httpx.AsyncHTTPTransport):
    def __init__(self, meter, arm, role, allowed):
        super().__init__(retries=0, trust_env=False)
        self.scope = (arm, role, allowed)
        self.meter = meter

    async def handle_async_request(self, request):
        return await self.meter.send(*self.scope, request, super().handle_async_request)


def guarded_runner(factory, meter, arm, allowed):
    from packages.loop_core.runner import LoopRunner

    def client(config, log, role="optimizer"):
        if config.chat_url != ENDPOINT or not config.api_key:
            raise StopSearch("missing configured DeepSeek credential or unexpected URL")
        llm = LLMClient(config, log)
        llm._client = httpx.AsyncClient(
            headers={"Authorization": "Bearer " + config.api_key},
            transport=GuardedTransport(meter, arm, role, allowed),
            timeout=httpx.Timeout(180, connect=15),
            follow_redirects=False,
            trust_env=False,
        )
        return llm

    def adapter(project, config, log):
        obj = LLMClassifierAdapter(config, log=log, full_output=True)
        obj.llm = client(config, log, "target")
        return obj

    return LoopRunner(factory, adapter_factory=adapter, llm_client_factory=client)


async def run(preview):
    from apps.api.app.api.routes import optimization
    from apps.api.app.core.database import SessionLocal, engine
    from apps.api.app.models import Report, Run

    if (
        preview["shared_settings_sha256"] != SETTINGS
        or preview["maximum_search_requests"] != LIMIT_CALLS
        or preview["gepa_batch_protocol"] != "independent_epoch_v1"
        or engine.url.get_backend_name() != "sqlite"
        or Path(engine.url.database).resolve() != exp.pilot.ROOT / "loopforge.db"
    ):
        raise StopSearch("unexpected search settings or database")
    key = exp.pilot.credentials()
    OUT.mkdir(mode=0o700, exist_ok=False)
    meter = Meter(OUT)
    with (OUT / "preflight.json").open("x") as fp:
        fp.write(canonical(preview))
    for arm in "BCD":
        payload = exp.search_payload(arm)
        for field in ("llm", "test_llm"):
            payload[field]["api_key"] = key
        body = optimization.RunRequest.model_validate(payload)
        train = [r for r in body.test_cases if r.partition == "train"]
        allowed = {r.question for r in body.optimizer.training_review.eligible(train)}
        allowed.update(r.question for r in body.test_cases if r.partition == "validation")
        if len(allowed) != 30 or not body.optimizer.defer_locked:
            raise StopSearch("invalid development or validation scope")
        queued = []
        created = optimization.create_search_run(body, queued.append)
        if not queued or queued != [created.get("run_id")]:
            raise StopSearch("job rejected")
        ident = queued[0]
        try:
            print("starting", arm, "run", ident, flush=True)
            with (OUT / f"{arm}.json").open("x") as fp:
                fp.write(canonical(created))
            runner = guarded_runner(SessionLocal, meter, arm, allowed)
            await runner.execute(ident)
            with SessionLocal() as db:
                report = db.query(Report).filter_by(run_id=ident).one()
                summary = json.loads(report.summary)
                if (
                    summary["recommendation"] != "pending_acceptance"
                    or db.get(Run, ident).run_config["frozen_search"]["engine"]
                    != body.optimizer.engine
                    or any(
                        report.resource_consumption[f"{k}_calls"] != meter.calls[arm, k]
                        for k in ("target", "optimizer")
                    )
                ):
                    raise StopSearch("run and HTTP ledger disagree")
                print(
                    "finished",
                    arm,
                    "baseline",
                    summary["baseline_score"],
                    "selected",
                    summary["validation_winner_score"],
                    "requests",
                    meter.calls.total(),
                    flush=True,
                )
        finally:
            clear_run_secrets(ident)
    print("completed", meter.calls.total(), "peak uncached CNY", meter.used / 1e6)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--live-search", action="store_true")
    parser.add_argument("--confirm-570-requests-5-cny", action="store_true")
    args = parser.parse_args(argv)
    if args.live_search != args.confirm_570_requests_5_cny:
        parser.error("live search requires both explicit confirmations")
    preview = exp.preflight_search()
    if not args.live_search:
        print(canonical(preview))
        return
    if OUT.exists():
        parser.error("search directory already exists; no automatic restart")
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(preview))
    except Exception as exc:  # noqa: BLE001 - never print request or database parameters
        message = str(exc) if isinstance(exc, StopSearch) else type(exc).__name__
        raise SystemExit(f"G02 stopped: {message}") from None


if __name__ == "__main__":
    main()
