"""LLM client for the reflective optimizer (OpenAI-compatible API)."""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

@dataclass
class LLMConfig:
    provider: str = "openai"
    model_name: str = "gpt-4o"
    api_base: str = "https://api.openai.com/v1"
    api_key: str = field(default="", repr=False)
    temperature: float = 0.7
    max_tokens: int = 4096
    timeout_seconds: int = 180
    seed: Optional[int] = None
    @property
    def chat_url(self) -> str:
        return self.api_base.rstrip("/") + "/chat/completions"

@dataclass
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

@dataclass
class LLMResponse:
    content: str
    usage: LLMUsage = field(default_factory=LLMUsage)
    finish_reason: str = "stop"
    parsed: Optional[dict] = None


class LLMClient:
    """OpenAI-compatible client for reflection, mutation, and judging."""

    def __init__(self, config: LLMConfig, log=None):
        self.config = config
        self._client: Optional[httpx.AsyncClient] = None
        self._total_usage = LLMUsage()
        self._log_cb = log  # 可选回调 str->None，把每次调用的请求/返回写入 run_logs

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            _read = max(60.0, float(getattr(self.config, "timeout_seconds", 60) or 60))
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=_read, write=15.0, pool=15.0),
                headers={
                    "Authorization": "Bearer " + self.config.api_key,
                    "Content-Type": "application/json",
                },
            )
        return self._client

    @property
    def total_usage(self) -> LLMUsage:
        return self._total_usage

    async def chat(self, messages, temperature=None, max_tokens=None, response_format=None, max_retries=4, tag=""):
        _t0 = time.monotonic()
        client = await self._get_client()
        body = {
            "model": self.config.model_name,
            "messages": messages,
            "temperature": temperature if temperature is not None else self.config.temperature,
            "max_tokens": max_tokens or self.config.max_tokens,
        }
        if response_format:
            body["response_format"] = response_format
        if self.config.seed is not None:
            body["seed"] = self.config.seed

        RETRYABLE = (429, 500, 502, 503, 504)
        for _attempt in range(max_retries):
            try:
                response = await client.post(self.config.chat_url, json=body)
                if response.status_code in RETRYABLE and _attempt < max_retries - 1:
                    _wait = 5 * (2 ** _attempt)
                    logger.warning("LLM 返回 %s，%d 秒后重试 (%d/%d)", response.status_code, _wait, _attempt + 1, max_retries)
                    await asyncio.sleep(_wait)
                    continue
                response.raise_for_status()
                break
            except httpx.TransportError as _e:
                # 连接失败（如服务重启/抖动），用更长间隔指数退避，熬过抖动窗口
                if _attempt < max_retries - 1:
                    _wait = 10 * (2 ** _attempt)
                    logger.warning("LLM 连接失败(%s)，%d 秒后重试 (%d/%d)", type(_e).__name__, _wait, _attempt + 1, max_retries)
                    await asyncio.sleep(_wait)
                    continue
                logger.error("LLM client error: %s", _e)
                raise
            except httpx.HTTPStatusError as _e:
                if _attempt < max_retries - 1:
                    _wait = 5 * (2 ** _attempt)
                    logger.warning("LLM HTTP 错误(%s)，%d 秒后重试 (%d/%d)", _e.response.status_code, _wait, _attempt + 1, max_retries)
                    await asyncio.sleep(_wait)
                    continue
                logger.error("LLM client error: %s", _e)
                raise

        try:
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
            usage_data = data.get("usage", {})
            input_tokens = usage_data.get("prompt_tokens", 0)
            output_tokens = usage_data.get("completion_tokens", 0)
            if any(
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
                for value in (input_tokens, output_tokens)
            ):
                raise ValueError("LLM API returned invalid token usage")
            usage = LLMUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                model=data.get("model", self.config.model_name),
            )
            self._total_usage.input_tokens += usage.input_tokens
            self._total_usage.output_tokens += usage.output_tokens
            parsed = None
            try:
                _p = json.loads(content)
                if isinstance(_p, dict):
                    parsed = _p
            except json.JSONDecodeError:
                json_marker = "```json"
                if json_marker in content:
                    try:
                        json_str = content.split(json_marker)[1].split("```")[0].strip()
                        _p = json.loads(json_str)
                        if isinstance(_p, dict):
                            parsed = _p
                    except (IndexError, json.JSONDecodeError):
                        pass
            _elapsed = time.monotonic() - _t0
            if self._log_cb:
                try:
                    self._log_cb(self._describe_call(tag, messages, content, usage, _elapsed))
                except Exception:
                    pass
            return LLMResponse(content=content, usage=usage,
                               finish_reason=choice.get("finish_reason", "stop"),
                               parsed=parsed)
        except httpx.HTTPStatusError as e:
            logger.error("LLM API error: %s", e.response.status_code)
            raise
        except Exception as e:
            logger.error("LLM client error: %s", e)
            raise

    async def reflect(self, current_prompt, optimization_goal, failure_cases, metrics):
        system_prompt = (
            "You are a Prompt Engineering expert. Analyze failures and return JSON "
            "with failure_clusters, root_causes, improvement_directions."
        )
        # Keep the structured execution evidence intact.  In particular, the
        # reflector needs the actual answer and trace rather than only a scalar
        # failure label.
        failure_text = json.dumps(failure_cases[:10], ensure_ascii=False)
        user_prompt = (
            "Optimization Goal: {}\n\n"
            "Current Prompt:\n---\n{}\n---\n\n"
            "Failed Cases:\n{}\n\n"
            "Metrics: {}\n\n"
            "Analyze and return structured JSON."
        ).format(optimization_goal, current_prompt, failure_text,
                 json.dumps(metrics, ensure_ascii=False))
        return await self.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.3,
            response_format={"type": "json_object"},
            tag="reflect",
        )

    async def mutate(self, current_prompt, optimization_goal, reflection, mutation_strategy, object_type="prompt"):
        guidance = {
            "local_repair": "只做最小、精准的局部修改。",
            "global_rewrite": "做较大幅度的结构调整，但保留原任务和意图。",
        }
        obj_label = "Prompt" if object_type == "prompt" else "SKILL.md"
        system_prompt = (
            "你是 Prompt 优化专家。当前待优化的 {} 可能很长，"
            "不要返回完整的新 {}，只返回你要修改的具体片段。"
            '返回 JSON 格式：{{"change_summary":"...","changes":[{{"find":"原文中要替换的精确片段","replace":"替换后的新片段"}}]}}。'
            "find 必须与原文中某一段完全一致；replace 是替换后的文本。"
            "如果新增内容，find 用原文末尾的一句话，replace 是那句话加新增内容。"
            "如果认为无需修改，changes 返回空数组。"
        ).format(obj_label, obj_label)
        user_prompt = (
            "Optimization Goal: {}\n\n"
            "Mutation Strategy: {} ({})\n\n"
            "当前 {} 内容:\n---\n{}\n---\n\n"
            "Root Causes: {}\n\n"
            "Improvement Directions: {}\n\n"
            "请只返回修改片段（JSON 的 changes），不要重复输出整个原文。"
        ).format(
            optimization_goal,
            mutation_strategy,
            guidance.get(mutation_strategy, "根据反馈做受控修改。"),
            obj_label,
            current_prompt,
            json.dumps(reflection.get("root_causes", []), ensure_ascii=False),
            json.dumps(reflection.get("improvement_directions", []), ensure_ascii=False),
        )
        temp = 0.7 if mutation_strategy == "global_rewrite" else 0.4
        return await self.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=temp,
            max_tokens=4096,
            response_format={"type": "json_object"},
            tag="mutate",
        )

    async def judge(self, question, answer, expected_answer, criteria=None):
        system_prompt = (
            "You are an evaluation judge. Score 0.0-1.0. "
            "Return JSON: {score, is_correct, reasoning, errors}."
        )
        user_prompt = "Question: {}\n\nAnswer: {}\n\nExpected: {}".format(
            question, answer, expected_answer)
        if criteria:
            user_prompt += "\n\nCriteria: " + json.dumps(criteria, ensure_ascii=False)
        return await self.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            response_format={"type": "json_object"},
            tag="judge",
        )

    @staticmethod
    def _describe_request(messages) -> str:
        parts = []
        for m in messages:
            role = m.get("role", "")
            c = m.get("content") or ""
            if role == "system":
                parts.append("system({}字)".format(len(c)))
            else:
                preview = str(c).replace("\n", " ")[:80]
                parts.append("{}:{}".format(role, preview))
        return " | ".join(parts) or "(空)"

    def _describe_call(self, tag, messages, content, usage, elapsed) -> str:
        req = self._describe_request(messages)
        resp = str(content or "").replace("\n", " ")
        if len(resp) > 200:
            resp = resp[:200] + "…"
        return "LLM·{}[{}]：请求[{}] → 返回[{}]（{} tok, {:.1f}s）".format(
            tag or "chat", self.config.model_name, req, resp, usage.total_tokens, elapsed)

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None
