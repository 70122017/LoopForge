"""Paired, scripted G03 wiring check using the site's real runner and upstream GEPA."""

import asyncio
import json
import re

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes.optimization import RunRequest, create_search_run
from apps.api.app.core.database import Base
from apps.api.app.models import Report, Run
from packages.benchmark.isolated import IsolatedRunner
from packages.loop_core.llm_client import LLMResponse, LLMUsage
from packages.optimizers import GEPA_VERSION

ORIGINAL = "按小数输出变化幅度，只返回数值。"
REWRITES = ("所有变动都输出负的小数。", "按小数输出变动率，上升为正，下降为负。")
# Synthetic only. Seed 15 reserves positions 3/5 for validation and 6/10 for the gate.
VALUES = (-11, 12, -13, -14, 15, 16, -17, 18, -19, -20)


def _case(i, value):
    direction = "下降" if value < 0 else "上升"
    topic = "本期销售收入同比" if i != 4 else "运输费用环比"
    return {
        "question": f"样本{i}：{topic}{direction}{abs(value)}%，请给出变动率。",
        "expected_answer": str(value / 100),
    }


def _job(mode):
    return RunRequest(
        project_name="G03 离线演练",
        task_name=mode,
        prompt_content=ORIGINAL,
        optimization_goal="正确处理增减方向，保留原本正确的结果。",
        grader={"kind": "numeric"},
        split_seed=15,
        optimizer_seed=13,
        max_rounds=2,
        max_candidates_per_round=1,
        max_tokens=20000,
        optimizer={
            "engine": "gepa",
            "selection": "pareto",
            "reflection": mode,
            "max_target_calls": 22,
            "max_optimizer_calls": 2,
        },
        llm={"model_name": "scripted-reflector", "api_base": "https://offline.invalid"},
        test_llm={"model_name": "scripted-target", "api_base": "https://offline.invalid"},
        test_cases=[_case(i, value) for i, value in enumerate(VALUES, 1)],
    )


def _units(text):
    # Transparent local proxy. No provider tokenizer, model request or billing.
    return len(re.findall(r"[a-zA-Z]+|[0-9]+|[^\sA-Za-z0-9]", text))


class _Script:
    """Use identical proposals on both sides so the mock cannot manufacture a win."""

    def __init__(self):
        self.inputs = []
        self.targets = []

    async def chat(self, messages, *, tag, **kwargs):
        text = messages[-1]["content"]
        if tag == "gepa_reflect":
            result = "```\n" + REWRITES[len(self.inputs)] + "\n```"
            self.inputs.append(text)
        elif tag == "classifier":
            instruction = messages[0]["content"]
            self.targets.append((instruction, text))
            value = int(re.search(r"(\d+)%", text).group(1))
            if instruction == REWRITES[0] or (instruction == REWRITES[1] and "下降" in text):
                value = -value
            elif instruction not in (ORIGINAL, REWRITES[1]):
                raise ValueError("Unknown offline prompt")
            result = str(value / 100)
        else:
            raise ValueError("Unknown offline role")
        return LLMResponse(
            result, LLMUsage(sum(_units(m["content"]) for m in messages), _units(result))
        )

    async def close(self):
        pass


def _rounds(trace, candidates):
    validation = [b for b in trace["batches"] if b["partition"] == "validation"]
    baseline = validation[0]
    rounds = []
    for step, candidate, batch in zip(trace["attempts"], candidates, validation[1:], strict=True):
        if (
            step["candidate_id"] != candidate["candidate_id"]
            or batch["candidate_id"] != candidate["candidate_id"]
            or batch["case_ids"] != baseline["case_ids"]
        ):
            raise ValueError("Inconsistent validation order or candidate")
        changes = [
            after - before
            for before, after in zip(baseline["scores"], batch["scores"], strict=True)
        ]
        rounds.append(
            {
                "parent": step["parent_index"],
                "positions": step["training_positions"],
                "pairs": step["contrasts"],
                "pool_index": step["pool_index"],
                "regression_passed": candidate["regression_passed"],
                "validation_fixed": changes.count(1),
                "validation_regressed": changes.count(-1),
                "input_chars": step["reflection_usage"]["input_chars"],
                "input_units": step["reflection_usage"]["input_tokens"],
            }
        )
    return rounds


async def _run(mode):
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        script = _Script()
        body = _job(mode)
        job = create_search_run(body, lambda _: None, isolated_sessions=sessions)
        if "error" in job:
            raise ValueError(job["error"])
        ident = job["run_id"]
        await IsolatedRunner(sessions, script).execute(ident)
        with sessions() as db:
            run = db.get(Run, ident)
            report = db.query(Report).filter_by(run_id=ident).one()
            split = run.run_config["dataset_split"]
            summary = json.loads(report.summary)
            comparison = report.candidate_comparison
            trace = comparison["search"]
            usage = report.resource_consumption
            steps = trace["attempts"]
            feedback = "\n".join(script.inputs)
            for position in split["validation_ids"] + split["locked_test_ids"]:
                case = body.test_cases[position - 1]
                if case.question in feedback or case.expected_answer in feedback:
                    raise ValueError("Non-training example in offline reflection")
            if (
                usage["target_calls"] != len(script.targets)
                or usage["optimizer_calls"] != len(script.inputs)
                or usage["retries_included"]
            ):
                raise ValueError("Offline accounting mismatch")
            rounds = _rounds(trace, comparison["candidates"])
            return (
                {
                    "mode": trace["reflection"],
                    "rounds": rounds,
                    "target_calls": usage["target_calls"],
                    "reflection_calls": usage["optimizer_calls"],
                    "reflection_input_units": sum(
                        s["reflection_usage"]["input_tokens"] for s in steps
                    ),
                    "reflection_input_chars": sum(
                        s["reflection_usage"]["input_chars"] for s in steps
                    ),
                    "simulated_gate_passed": summary["locked_test_passed"],
                },
                script,
                [body.test_cases[i - 1] for i in split["train_ids"]],
            )
    finally:
        engine.dispose()


async def compare():
    standard, left, train = await _run("standard")
    contrastive, right, other_train = await _run("contrastive")
    # The only permitted difference is the additional feedback attached to a miss.
    if (
        train != other_train
        or left.targets != right.targets
        or len(left.inputs) != len(right.inputs)
    ):
        raise ValueError("Different target or rewrite schedules")
    for a, b in zip(left.inputs, right.inputs, strict=True):
        if a != re.sub(r"### Contrast\n[^\n]*\n\n", "", b):
            raise ValueError("Unpaired reflection inputs")
    for a, b in zip(standard["rounds"], contrastive["rounds"], strict=True):
        if any(a[k] != b[k] for k in ("parent", "positions", "pool_index", "regression_passed")):
            raise ValueError("Inconsistent parent, batch or candidate lineage")
    example = next(
        (p for s in contrastive["rounds"] for p in s["pairs"] if p["success_position"]), None
    )
    if not example or left.inputs == right.inputs:
        raise ValueError("Demo did not exercise contrastive reflection")
    return {
        "source": "offline_simulation",
        "gepa": GEPA_VERSION,
        "selection": "pareto",
        "external_requests": 0,
        "token_unit": "local_regex_v1",
        "scripted_rewrites": list(REWRITES),
        "example": {
            role: train[example[role + "_position"] - 1].question for role in ("failure", "success")
        },
        "standard": standard,
        "contrastive": contrastive,
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(compare()), ensure_ascii=False, indent=2))
