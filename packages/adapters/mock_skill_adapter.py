"""Mock adapter for Skills optimization testing.

Simulates a Skills-based AI application that returns tool calls,
field mappings, and structured traces.
"""

import asyncio
import random
from typing import ClassVar

from packages.adapters.protocol import (
    AdapterRequest,
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)


class MockSkillAdapter(BaseAdapter):
    """Mock adapter that simulates a Skills-based AI application.

    Simulates a bond-market Q&A system that uses tools to query data.
    The adapter returns structured traces with tool_calls, field_mappings,
    and intent information — required for Skills optimization (D37).
    """

    # Simulated tools
    TOOLS: ClassVar[dict[str, dict[str, str]]] = {
        "bond_info": {"name": "query_bond_info", "description": "查询债券基本信息"},
        "bond_trade": {"name": "query_bond_trades", "description": "查询债券成交数据"},
        "bond_price": {"name": "query_bond_price", "description": "查询债券价格"},
        "market_index": {"name": "query_market_index", "description": "查询市场指数"},
    }

    # Field mappings for different user expressions
    FIELD_MAPPINGS: ClassVar[dict[str, dict[str, str]]] = {
        "中介": {"field": "intermediary_trade_count", "source": "中介成交"},
        "XBOND": {"field": "xbond_trade_count", "source": "XBOND成交"},
        "中介成交笔数": {"field": "intermediary_trade_count", "source": "中介成交"},
        "XBOND成交笔数": {"field": "xbond_trade_count", "source": "XBOND成交"},
        "成交笔数": {"field": "total_trade_count", "source": "总成交"},
        "收益率": {"field": "yield_rate", "source": "收益率"},
        "净价": {"field": "net_price", "source": "净价"},
        "发行规模": {"field": "issue_scale", "source": "发行规模"},
    }

    def __init__(self, failure_rate: float = 0.3, field_mapping_error_rate: float = 0.4):
        self.failure_rate = failure_rate
        self.field_mapping_error_rate = field_mapping_error_rate
        self._call_count = 0

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        self._call_count += 1
        await asyncio.sleep(random.uniform(0.05, 0.2))
        latency_ms = random.uniform(300, 1200)

        question = request.input.get("question", "")

        # Simulate tool selection failure
        if random.random() < self.failure_rate:
            return AdapterResponse(
                answer="无法识别查询意图",
                error="tool_selection_failed",
                latency_ms=latency_ms,
                usage=UsageData(input_tokens=150, output_tokens=20),
            )

        # Determine which tool to use
        tool, params = self._select_tool(question)

        # Simulate field mapping error
        field_mapping_error = random.random() < self.field_mapping_error_rate

        trace = TraceData(
            intent=self._detect_intent(question),
            tool_calls=[{
                "tool": tool["name"],
                "params": params,
                "result": {"status": "success", "data": {"count": random.randint(10, 500)}},
            }],
            field_mappings=[{
                "user_expression": self._extract_key_term(question),
                "mapped_field": params.get("field", "unknown") if not field_mapping_error else "unknown_field",
                "confidence": 0.3 if field_mapping_error else 0.9,
            }],
            steps=[
                {"step": 1, "action": "parse_question", "result": "ok"},
                {"step": 2, "action": "select_tool", "tool": tool["name"], "result": "ok"},
                {"step": 3, "action": "map_fields", "result": "error" if field_mapping_error else "ok"},
                {"step": 4, "action": "execute_query", "result": "ok"},
                {"step": 5, "action": "format_response", "result": "ok"},
            ],
        )

        if field_mapping_error:
            return AdapterResponse(
                answer="查询完成，但部分字段未正确映射",
                trace=trace,
                latency_ms=latency_ms,
                usage=UsageData(input_tokens=200, output_tokens=80),
            )

        return AdapterResponse(
            answer="债券 {} 的{}为 {} 笔".format(
                params.get("bond_code", "未知"),
                params.get("field", "成交"),
                random.randint(10, 500),
            ),
            trace=trace,
            latency_ms=latency_ms,
            usage=UsageData(input_tokens=180, output_tokens=60),
        )

    def _select_tool(self, question: str) -> tuple:
        """Select the appropriate tool based on the question."""
        if any(kw in question for kw in ["成交", "笔数", "交易"]):
            return self.TOOLS["bond_trade"], {"bond_code": "210205.IB", "field": "trade_count"}
        elif any(kw in question for kw in ["价格", "净价", "收益率"]):
            return self.TOOLS["bond_price"], {"bond_code": "210205.IB", "field": "net_price"}
        elif any(kw in question for kw in ["发行", "规模", "期限"]):
            return self.TOOLS["bond_info"], {"bond_code": "210205.IB", "field": "issue_scale"}
        else:
            return self.TOOLS["bond_info"], {"bond_code": "210205.IB", "field": "basic_info"}

    def _detect_intent(self, question: str) -> str:
        if any(kw in question for kw in ["成交", "笔数"]):
            return "query_trade_data"
        elif any(kw in question for kw in ["价格", "收益率"]):
            return "query_price_data"
        elif any(kw in question for kw in ["发行", "规模"]):
            return "query_bond_info"
        return "general_query"

    def _extract_key_term(self, question: str) -> str:
        for term in ["中介成交笔数", "XBOND成交笔数", "中介", "XBOND", "成交笔数", "收益率", "净价", "发行规模"]:
            if term in question:
                return term
        return question[:10]

    async def health_check(self) -> bool:
        return True

    @property
    def capabilities(self) -> dict:
        return {
            "traces": True,
            "usage": True,
            "latency": True,
            "tool_calls": True,
            "field_mappings": True,
        }
