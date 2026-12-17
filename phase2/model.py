"""Bounded DeepSeek calls and deterministic dependencies for the offline smoke."""

import asyncio
from collections import Counter
import json
import os
from pathlib import Path
from time import perf_counter

from dotenv import dotenv_values
import httpx

from packages.loop_core.llm_client import LLMClient, LLMConfig, LLMResponse, LLMUsage


MODEL = "deepseek-flash"
API_BASE = "https://api.deepseek.com"
OPT_EVALS = 20
REFLECTION_CALLS = 4
MAX_PAID_REQUESTS = 64
MAX_EXTRACTION_OUTPUT_TOKENS = 1536
MAX_REFLECTION_OUTPUT_TOKENS = 4096
GOAL = (
    "Improve recruitment email category and normalized field extraction while "
    "keeping unsupported fields null and citing source evidence."
)
SMOKE_MARKER = "Phase 2 offline smoke marker."


class ModelCallError(RuntimeError):
    """A sanitized model transport, response, or budget error."""


class DeepSeekPilot:
    def __init__(self, dotenv_path: Path, *, request_limit: int = MAX_PAID_REQUESTS):
        if request_limit < 1:
            raise ValueError("Request limit must be positive")
        key_name = "LOOPFORGE_GEPA_MODEL_API_KEY"
        key = os.environ.get(key_name) or dotenv_values(dotenv_path).get(key_name)
        if not key or not key.strip() or key.lower().startswith("sk-your-"):
            raise ModelCallError(f"Missing {key_name}")
        self.client = httpx.Client(
            headers={"Authorization": f"Bearer {key.strip()}"},
            timeout=httpx.Timeout(36.0, connect=8.0),
            follow_redirects=False,
        )
        self.ledger: list[dict] = []
        self.by_phase: Counter = Counter()
        self.blocked: str | None = None
        self.request_limit = request_limit

    def complete(self, phase, messages, *, json_mode, temperature=0.0, max_tokens=None):
        if self.blocked:
            raise ModelCallError(self.blocked)
        is_reflection = phase.endswith(":reflection")
        if len(self.ledger) >= self.request_limit or (
            is_reflection and self.by_phase[phase] >= REFLECTION_CALLS
        ):
            raise ModelCallError("Configured request budget exhausted")

        entry = {"phase": phase, "usage": None, "http_status": None, "error": None}
        self.ledger.append(entry)
        self.by_phase[phase] += 1
        output_limit = MAX_REFLECTION_OUTPUT_TOKENS if is_reflection else MAX_EXTRACTION_OUTPUT_TOKENS
        body = {
            "model": MODEL,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "temperature": temperature,
            "max_tokens": min(max_tokens, output_limit) if max_tokens else output_limit,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        started = perf_counter()
        try:
            response = self.client.post(API_BASE + "/chat/completions", json=body)
            entry["http_status"] = response.status_code
            response.raise_for_status()
            result = response.json()
            usage = result.get("usage")
            if isinstance(usage, dict):
                entry["usage"] = {
                    field: usage[field] for field in ("prompt_tokens", "completion_tokens")
                    if type(usage.get(field)) is int and usage[field] >= 0
                }
            choice = result["choices"][0]
            entry["finish_reason"] = str(choice.get("finish_reason") or "")
            if entry["finish_reason"] == "length":
                entry["error"] = "Model output exceeded the response token limit"
                return "", entry["usage"]
            return choice["message"]["content"] or "", entry["usage"]
        except httpx.HTTPStatusError as exc:
            entry["error"] = self.blocked = f"DeepSeek HTTP {exc.response.status_code}"
            raise ModelCallError(self.blocked) from None
        except httpx.TransportError as exc:
            entry["error"] = self.blocked = f"DeepSeek {type(exc).__name__}"
            raise ModelCallError(self.blocked) from None
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            entry["error"] = "Invalid DeepSeek response envelope"
            raise ModelCallError(entry["error"]) from None
        finally:
            entry["elapsed_ms"] = round((perf_counter() - started) * 1000, 2)

    def close(self):
        self.client.close()


class LoopForgeReflection(LLMClient):
    """Keep the production reflect/mutate templates and share pilot transport."""

    def __init__(self, model: DeepSeekPilot):
        super().__init__(LLMConfig(model_name=MODEL, api_base=API_BASE))
        self.model = model

    async def chat(self, messages, temperature=None, max_tokens=None, response_format=None,
                   max_retries=1, tag=""):
        content, counts = await asyncio.to_thread(
            self.model.complete, "loopforge:reflection", messages,
            json_mode=bool(response_format), temperature=temperature or 0.0,
            max_tokens=max_tokens,
        )
        counts = counts or {}
        usage = LLMUsage(counts.get("prompt_tokens", 0), counts.get("completion_tokens", 0), MODEL)
        self._total_usage.input_tokens += usage.input_tokens
        self._total_usage.output_tokens += usage.output_tokens
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            parsed = None
        return LLMResponse(content, usage, parsed=parsed if isinstance(parsed, dict) else None)


class SmokeReflection:
    total_usage = LLMUsage()

    async def reflect(self, *_args):
        return LLMResponse("", LLMUsage(), parsed={"root_causes": ["offline smoke"]})

    async def mutate(self, prompt, goal, reflection, strategy, object_type):
        content = f"{prompt}\n\n{SMOKE_MARKER} {strategy}"
        return LLMResponse("", LLMUsage(), parsed={"content": content})


def smoke_completion(prompt: str, case: dict):
    label = case["expected"]
    fields = (
        "company", "position", "interview_time", "deadline", "meeting_url", "assessment_url",
    )
    improved = SMOKE_MARKER in prompt
    result = {
        "category": label["category"] if improved else "other",
        "requires_reply": label.get("requires_reply", False) if improved else False,
        "language": label.get("language", "other"),
        "confidence": 0.9,
        "summary": "Synthetic offline smoke output",
    }
    if improved:
        result.update({key: label.get(key) for key in fields})
        result["field_evidence"] = {
            key: str(label[key]) for key in ("company", "position") if label.get(key)
        }
    return json.dumps(result, ensure_ascii=False), None
