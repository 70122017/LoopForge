"""One paid attempt per operation. The transport has no knowledge of the project key."""

import asyncio
import json
from time import monotonic

from packages.benchmark import finqa_g04_data as data
from packages.benchmark.finqa_g02_search import ENDPOINT, Meter, StopSearch
from packages.benchmark.materials import canonical, digest
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers.search_value import ARMS


def target(prompt, question):
    return {
        **data.TARGET,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": question}],
    }


def schedule_for(versions, locked):
    """The same ordering as the paired gate. Identical instructions run only once."""
    seen, schedule = set(), []
    for arm in ARMS:
        prompt = versions[arm]
        if prompt not in seen:
            seen.add(prompt)
            schedule.extend((arm, digest(target(prompt, c.question))) for c in locked)
    return schedule


class G04Meter(Meter):
    """Reuse G02's write-before-send ledger and peak, uncached cost reservation."""

    def __init__(self, directory, *, schedule=None):
        super().__init__(directory)
        self.schedule = None if schedule is None else tuple(schedule)
        self.phase = "search" if schedule is None else "acceptance"
        limits = data.STAGES[self.phase]
        self.limit_calls = (
            limits["calls"] if schedule is None else min(limits["calls"], len(self.schedule))
        )
        self.limit_micro_cny = limits["micro_cny"]
        self.deadline = monotonic() + data.g02.RUN_LIMITS["max_seconds"]
        self.tokens = 0

    def check_scope(self, arm, role, allowed, body):
        if self.schedule is not None:
            n = self.calls.total()
            if n >= len(self.schedule) or role != "target" or arm != "acceptance":
                raise StopSearch("unexpected acceptance request")
            arm, expected = self.schedule[n]
            if digest(body) != expected:
                raise StopSearch("request differs from the frozen schedule")
            self.per_arm = data.LIMITS["acceptance"]
            return arm
        if arm not in data.LIMITS["search"]:
            raise StopSearch("invalid search stage")
        self.per_arm = data.LIMITS["search"][arm]
        messages = body["messages"]
        if role == "target":
            prompt, question = (m["content"] for m in messages)
            if question not in allowed or body != target(prompt, question):
                raise StopSearch("target outside reviewed question set")
        elif body != {**data.EDIT, "messages": messages} or not allowed:
            raise StopSearch("unauthorized editor")
        return arm


class Client:
    """The caller supplies an HTTP client. Tests inject an in-memory HTTP transport."""

    def __init__(self, http, directory, *, train=(), validation=(), schedule=None):
        self.http = http
        self.meter = G04Meter(directory, schedule=schedule)
        self.stage = self.meter.phase
        self.train = {c.question: c.reference for c in train}
        self.validation = {c.question for c in validation}
        self.ledger = []

    def _scope(self, tag, messages):
        if self.stage == "acceptance" and tag == "classifier":
            return "acceptance", None
        if self.stage not in ("direct", "search") or self.meter.schedule is not None:
            raise StopSearch("unexpected operation")
        arm = "S" if self.stage == "direct" else "GK"
        if tag == "classifier":
            if arm == "GK":
                return arm, self.train.keys() | self.validation
            index = self.meter.calls["S", "target"]
            if index < len(self.train):
                if messages[0]["content"] != data.pilot.RULE:
                    raise StopSearch("direct development requires P0")
                return arm, {list(self.train)[index]}
            return arm, self.validation
        if (arm, tag) not in {("S", "direct_rewrite"), ("GK", "gepa_reflect")}:
            raise StopSearch("wrong editor for search arm")
        content = "\n".join(m["content"] for m in messages)
        if len(canonical(messages).encode()) > 64000 or any(
            q in content or json.dumps(q, ensure_ascii=False) in content for q in self.validation
        ):
            raise StopSearch("invalid feedback scope or length")
        if arm == "S":
            packet = json.loads(messages[-1]["content"])
            failures = packet["failures"]
            if (
                messages[0]["content"] != data.EDITOR
                or packet["prompt"] != data.pilot.RULE
                or packet["goal"] != data.g02.GOAL
                or self.meter.calls["S", "target"] != len(self.train)
                or not failures
                or any(
                    r["question"] not in self.train or self.train[r["question"]] != r["expected"]
                    for r in failures
                )
            ):
                raise StopSearch("unexpected direct feedback")
        return arm, True

    async def chat(self, messages, *, tag, **kwargs):
        arm, allowed = self._scope(tag, messages)
        role = "target" if tag == "classifier" else "optimizer"
        config = data.TARGET if role == "target" else data.EDIT
        body = {**config, "messages": messages}
        request = self.http.build_request("POST", ENDPOINT, json=body)
        # Same conservative input bound as the G02 monetary reservation.
        bound = len(request.content) + 1024 + 128 * len(messages) + config["max_tokens"]
        meter = self.meter
        remaining = meter.deadline - monotonic()
        if remaining <= 0 or meter.tokens + bound > data.g02.RUN_LIMITS["max_tokens"]:
            raise StopSearch("time or token budget exhausted")
        async with asyncio.timeout(remaining):
            response = await meter.send(arm, role, allowed, request, self.http.send)
        result = response.json()
        content = result["choices"][0]["message"]["content"]
        if result.get("model") != config["model"] or not content.strip():
            meter.stopped = True
            raise StopSearch("unexpected model or empty completion")
        usage = result["usage"]
        used = LLMUsage(usage["prompt_tokens"], usage["completion_tokens"], result["model"])
        meter.tokens += used.total_tokens
        self.ledger.append((tag, used.total_tokens))
        return LLMResponse(content, used)

    async def answer(self, prompt, question):
        reply = await self.chat(target(prompt, question)["messages"], tag="classifier")
        return reply.content, reply.usage.total_tokens

    async def close(self):
        # The same caller-owned client is still needed for S after GEPA closes its adapter.
        pass
