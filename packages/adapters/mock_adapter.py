"""Mock adapter for testing the Loop/GEPA pipeline without a real AI app."""

import asyncio
import random

from packages.adapters.protocol import (
    AdapterRequest,
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)


class MockAdapter(BaseAdapter):
    """Returns synthetic responses for testing.

    The mock adapter simulates a simple intent-classification system.
    It can be configured to exhibit specific failure patterns for testing
    the optimization pipeline.
    """

    def __init__(self, failure_rate: float = 0.3):
        self.failure_rate = failure_rate
        self._call_count = 0

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        self._call_count += 1
        await asyncio.sleep(random.uniform(0.05, 0.2))  # simulate network latency
        latency_ms = random.uniform(200, 800)

        # Simulate failure
        if random.random() < self.failure_rate:
            return AdapterResponse(
                answer="I don't understand.",
                error="classification_failed",
                latency_ms=latency_ms,
                usage=UsageData(input_tokens=120, output_tokens=8),
            )

        question = request.input.get("question", "")
        # Simple keyword-based classification
        keywords = {
            "payment": ["扣款", "支付", "付款", "扣了", "钱扣了", "扣钱"],
            "refund": ["退款", "退钱", "退回来", "退货", "退"],
            "logistics": ["快递", "物流", "发货", "配送", "运输"],
            "account": ["账号", "密码", "登录", "注册", "账户"],
        }
        intent = "other"
        for label, kws in keywords.items():
            if any(kw in question for kw in kws):
                intent = label
                break

        return AdapterResponse(
            answer=f'{{"intent": "{intent}"}}',
            trace=TraceData(
                intent=intent,
                tool_calls=[{"tool": "classify", "params": {"text": question}}],
                field_mappings=[{"field": "intent", "value": intent}],
            ),
            usage=UsageData(
                input_tokens=random.randint(80, 200),
                output_tokens=random.randint(10, 50),
            ),
            latency_ms=latency_ms,
        )

    async def health_check(self) -> bool:
        return True

    @property
    def capabilities(self) -> dict:
        return {
            "traces": True,
            "usage": True,
            "latency": True,
            "tool_calls": True,
        }
