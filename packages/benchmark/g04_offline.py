"""G04 smoke experiment. Fixed synthetic inputs, isolated database, no model transport."""

import asyncio
import json
import re

from apps.api.app.api.routes.optimization import RunRequest
from packages.benchmark.g03_offline import _units
from packages.benchmark.g04_compare import compare_search, counts
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers import GEPA_VERSION
from packages.optimizers.search_value import (
    ARMS,
    Case,
    OfflineGate,
    fingerprint,
)

P0 = "请用小数表示变动率，只返回数值。"
DIRECT = "变动率用小数表示。遇到“下降”时输出负数，其他情况输出正数。"
BAD = "所有变动都输出负的小数。"
GOOD = "变动率用小数表示，上升为正，下降或减少为负。"
SCENARIOS = {"early": (GOOD, GOOD), "later": (BAD, GOOD)}
GOAL = "修复变动方向错误，保留原本正确的数值和单位。"


def _cases():
    result = []
    for part, values in (
        ("train", [-11, 12, -14, -17, 18, -19]),
        ("validation", [-13, 15, -21]),
        ("locked_test", [16, -20, -22, 23]),
    ):
        for amount in values:
            direction = (
                "上升" if amount > 0 else "减少" if amount in (-14, -19, -21, -22) else "下降"
            )
            i = len(result) + 1
            result.append(
                Case(
                    i,
                    part,
                    f"company-{i}",
                    f"样本{i}：收入同比{direction}{abs(amount)}%，变动率是多少？",
                    str(amount / 100),
                )
            )
    return result


def _job(cases):
    return RunRequest(
        project_name="G04 离线演练",
        task_name="一次改写与多轮搜索",
        prompt_content=P0,
        optimization_goal=GOAL,
        grader={"kind": "numeric"},
        optimizer_seed=13,
        max_rounds=2,
        max_candidates_per_round=1,
        max_tokens=20000,
        optimizer={
            "engine": "gepa",
            "selection": "pareto",
            "defer_locked": True,
            "max_target_calls": 21,
            "max_optimizer_calls": 2,
            "acceptance_budget": {"max_target_calls": 16, "max_tokens": 20000, "max_seconds": 60},
        },
        llm={"model_name": "scripted-reflector", "api_base": "https://offline.invalid"},
        test_llm={"model_name": "scripted-target", "api_base": "https://offline.invalid"},
        test_cases=[
            {
                "question": c.question,
                "expected_answer": c.reference,
                "partition": c.partition,
                "family_id": c.family,
            }
            for c in cases
        ],
    )


class _Script:
    """Fail closed on a new prompt, role, split leak, or an extra rewrite."""

    def __init__(self, proposals, cases):
        self.proposals = proposals
        self.cases = cases
        self.stage = "search"
        self.ledger = []
        self.edits = 0
        self.direct_calls = 0

    async def chat(self, messages, *, tag, **kwargs):
        text = messages[-1]["content"]
        if tag == "classifier":
            case = next(c for c in self.cases if c.question == text)
            if (case.partition == "locked_test") != (self.stage == "acceptance"):
                raise ValueError("验收题未隔离")
            prompt = messages[0]["content"]
            if prompt not in (P0, DIRECT, BAD, GOOD):
                raise ValueError("未知模拟指令")
            value = int(re.search(r"(\d+)%", text)[1]) / 100
            negative = (
                prompt == BAD
                or (prompt in (DIRECT, GOOD) and "下降" in text)
                or (prompt == GOOD and "减少" in text)
            )
            result = str(-value if negative else value)
        else:
            content = "\n".join(m["content"] for m in messages)
            for c in self.cases:
                if c.partition != "train" and (c.question in content or c.reference in content):
                    raise ValueError("非开发题进入改写")
            if tag == "gepa_reflect" and self.stage == "search":
                result = "```\n" + self.proposals[self.edits] + "\n```"
                self.edits += 1
            elif tag == "direct_rewrite" and self.stage == "direct" and not self.direct_calls:
                self.direct_calls += 1
                result = DIRECT
            else:
                raise ValueError("未知或重复改写")
        usage = LLMUsage(sum(_units(m["content"]) for m in messages), _units(result))
        self.ledger.append((tag, usage.total_tokens))
        return LLMResponse(result, usage)

    async def answer(self, prompt, question):
        reply = await self.chat(
            [{"role": "system", "content": prompt}, {"role": "user", "content": question}],
            tag="classifier",
        )
        return reply.content, reply.usage.total_tokens

    async def close(self):
        pass


async def scenario(name):
    cases = _cases()
    body = _job(cases)
    grader = body.grader
    train, validation, locked = [
        [c for c in cases if c.partition == part] for part in ("train", "validation", "locked_test")
    ]
    script = _Script(SCENARIOS[name], cases)
    search = await compare_search(body, script, train, validation)
    versions, costs = search["versions"], search["costs"]
    prompts, winner, vals = search["prompts"], search["winner"], search["validation"]
    first = search["trace"]["first_proposal"]
    rounds = search["trace"]["attempts"]
    direct_end = len(script.ledger)
    settings = {"target": body.test_llm.model_name, "grader": grader.model_dump(), "scenario": name}
    gate = OfflineGate(versions, locked, settings)
    script.stage = "acceptance"
    result = await gate.run(
        versions,
        locked,
        settings,
        script.answer,
        grader,
        max_calls=body.optimizer.acceptance_budget.max_target_calls,
    )
    if counts(script.ledger[direct_end:]) != {
        "target_calls": result["calls"],
        "optimizer_calls": 0,
        "units": result["units"],
    }:
        raise ValueError("验收用量不一致")
    return {
        "scenario": name,
        "first": first,
        "stop": search["stop"],
        "rounds": [
            {
                "round": s["round"],
                "prompt": prompts[s.get("candidate_id")] if "candidate_id" in s else None,
                "selected": s.get("candidate_id") == winner and winner is not None,
                "validation": int(sum(vals[s["candidate_id"]].values()))
                if s.get("candidate_id") in vals and "candidate_id" in s
                else None,
            }
            for s in rounds
        ],
        "direct": search["direct"],
        "arms": {
            a: dict(
                prompt=versions[a],
                sha256=fingerprint(versions[a]),
                usage=costs[a],
                **result["by_arm"][a],
            )
            for a in ARMS
        },
        "validation_count": len(validation),
        "train_count": len(train),
        "increment": {key: costs["GK"][key] - first["usage"][key] for key in costs["GK"]},
        "total": counts(script.ledger),
        "acceptance": result,
    }


async def compare():
    return {
        "source": "offline_simulation",
        "protocol": "g04-offline-v1",
        "gepa": GEPA_VERSION,
        "external_requests": 0,
        "token_unit": "local_regex_v1",
        "scenarios": [await scenario(name) for name in SCENARIOS],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(compare()), ensure_ascii=False, indent=2))
