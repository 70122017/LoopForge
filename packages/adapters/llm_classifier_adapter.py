"""LLM 分类 Adapter：把 Prompt + 问题发给 LLM，让 LLM 按 Prompt 分类。

与 MockAdapter 不同，这个 adapter 真读 Prompt：
Prompt 越好，LLM 分类越准，GEPA 优化才有真实意义。
"""

import json
import time

from packages.adapters.errors import ADAPTER_REQUEST_ERRORS
from packages.adapters.protocol import (
    AdapterRequest,
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)
from packages.loop_core.llm_client import (
    LLMClient,
    LLMConfig,
    LLMOutputError,
    LLMProviderError,
    completion_error,
)


def classifier_messages(content: str, question: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": content},
        {"role": "user", "content": question},
    ]


class LLMClassifierAdapter(BaseAdapter):
    """被测 AI 应用 = 一个 LLM，按 Prompt 指令对用户问题分类。

    把待优化的 Prompt 作为 system 指令，用户问题作为 user 输入，
    让 LLM 输出分类结果。Prompt 质量直接决定分类准确率。
    """

    def __init__(self, config: LLMConfig, log=None, *, full_output: bool = False):
        self.full_output = full_output
        self.config = config
        self.llm = LLMClient(config, log=log)

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        start = time.time()
        question = request.input.get("question", "")
        messages = classifier_messages(request.artifact_content, question)
        try:
            full_limit = self.config.max_tokens
            if not self.config.exchange:
                full_limit = min(1024, full_limit)
            resp = await self.llm.chat(
                messages, temperature=0.0,
                max_tokens=full_limit if self.full_output else 60,
                response_format={"type": "json_object"} if self.config.json_output else None,
                tag="classifier",
            )
            answer = (resp.content or "") if self.full_output else (resp.content or "").strip()
            intent = self._extract_intent(answer)
            latency_ms = (time.time() - start) * 1000
            return AdapterResponse(
                answer=answer,
                trace=TraceData(intent=intent, tool_calls=[], field_mappings=[], steps=[]),
                error=completion_error(resp.finish_reason) if self.full_output else None,
                usage=(
                    UsageData(resp.usage.input_tokens, resp.usage.output_tokens)
                    if resp.usage.reported else None
                ),
                latency_ms=latency_ms,
            )
        except LLMOutputError as exc:
            return AdapterResponse(
                error=str(exc),
                usage=UsageData(exc.usage.input_tokens, exc.usage.output_tokens),
                latency_ms=(time.time() - start) * 1000,
            )
        except ADAPTER_REQUEST_ERRORS as e:
            latency_ms = (time.time() - start) * 1000
            return AdapterResponse(
                answer=None,
                error=f"{type(e).__name__}: classifier request failed",
                usage=UsageData(input_tokens=0, output_tokens=0),
                latency_ms=latency_ms,
            )

    @staticmethod
    def _extract_intent(raw: str) -> str | None:
        """从 LLM 返回里提取分类标签，兼容纯文本 / JSON / 多行。"""
        if not raw:
            return None
        s = raw.strip().strip("`").strip()
        # 优先尝试 JSON
        try:
            data = json.loads(s)
            if isinstance(data, dict):
                for key in ("intent", "category", "type", "label", "class", "result", "answer"):
                    if data.get(key):
                        return str(data[key]).strip().lower()
                # 取第一个值
                for v in data.values():
                    if isinstance(v, str) and v:
                        return v.strip().lower()
            return None
        except (json.JSONDecodeError, ValueError):
            pass
        # 去掉常见前缀，只留核心标签
        s = s.lower().replace("分类", "").replace("结果", "").replace("：", " ").replace(":", " ").strip()
        # 提取英文标签（payment/refund/logistics/account/other）
        for label in ("payment", "refund", "logistics", "account", "other"):
            if label in s:
                return label
        # 提取中文标签
        cn_map = {"支付": "payment", "退款": "refund", "物流": "logistics", "账号": "account", "其他": "other"}
        for cn, en in cn_map.items():
            if cn in raw:
                return en
        # 兜底：返回第一个词
        first = s.split()[0] if s.split() else s
        return first[:30]

    async def health_check(self) -> bool:
        try:
            await self.llm.chat(
                [
                    {"role": "system", "content": "Return OK."},
                    {"role": "user", "content": "health_check"},
                ],
                temperature=0.0,
                max_tokens=1,
                max_retries=1,
                tag="health_check",
            )
            return True
        except (*ADAPTER_REQUEST_ERRORS, LLMProviderError):
            return False

    async def close(self) -> None:
        await self.llm.close()

    @property
    def capabilities(self) -> dict:
        return {"traces": True, "usage": True, "latency": True, "tool_calls": False}
