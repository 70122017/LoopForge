"""Mock LLM client for dry-run testing without real API calls."""

import json

from packages.loop_core.llm_client import LLMClient, LLMConfig, LLMResponse, LLMUsage


class MockLLMClient(LLMClient):
    """Mock LLM client that returns synthetic responses."""

    def __init__(self):
        config = LLMConfig(provider="mock", model_name="mock-judge")
        super().__init__(config)

    async def _get_client(self):
        return None

    async def chat(
        self,
        messages,
        temperature=None,
        max_tokens=None,
        response_format=None,
        **kwargs,
    ):
        system = messages[0].get("content", "") if messages else ""
        if "judge" in system.lower() or "evaluation" in system.lower():
            return self._mock_judge(messages)
        elif "failure" in system.lower() or "analyze" in system.lower():
            return self._mock_reflect(messages)
        elif "improve" in system.lower() or "modify" in system.lower():
            return self._mock_mutate(messages)
        return LLMResponse(content="{}", usage=LLMUsage(model="mock"), parsed={})

    def _mock_reflect(self, messages) -> LLMResponse:
        data = {
            "failure_clusters": [
                {"name":"口语歧义","count":5,"description":"口语化表达无法正确映射","examples":["钱扣了","退钱"]},
                {"name":"支付退款混淆","count":3,"description":"支付和退款意图容易混淆","examples":["付了两次款"]},
            ],
            "root_causes": [
                {"cluster":"口语歧义","cause":"Prompt缺少口语映射规则","confidence":0.9},
                {"cluster":"支付退款混淆","cause":"未区分支付流程和退款请求","confidence":0.85},
            ],
            "improvement_directions": [
                {"priority":1,"target":"分类规则","action":"增加口语化映射示例","expected_impact":"提升口语准确率"},
                {"priority":2,"target":"支付退款区分","action":"添加退款关键词判断规则","expected_impact":"减少混淆"},
            ],
        }
        return LLMResponse(content=json.dumps(data,ensure_ascii=False), usage=LLMUsage(input_tokens=500,output_tokens=300,model="mock"), parsed=data)

    def _mock_mutate(self, messages) -> LLMResponse:
        user = messages[-1].get("content","") if len(messages) > 1 else ""
        is_global = "global_rewrite" in user
        new_content = (
            "你是一个专业的客服工单分类助手。请仔细阅读用户描述，准确判断工单类型。\n\n"
            "## 分类规则\n"
            "1. 账号：登录、密码、注册、账户状态\n"
            "2. 支付：扣款、付款、支付失败、重复扣款\n"
            "3. 物流：快递、发货、配送、物流查询\n"
            "4. 退款：退钱、退货退款、申请退款（关键词：退、返还、退回）\n"
            "5. 其他\n\n"
            "## 口语化映射\n"
            "钱扣了→支付 | 怎么退钱→退款 | 快递没动→物流 | 登不上→账号\n\n"
            "## 输出格式\n"
            "{intent: 分类名称}"
        ) if is_global else (
            "你是一个客服工单分类助手。判断类型：账号、支付、物流、退款、其他。\n"
            "注意：涉及退、返还、退回等关键词归类为退款。\n"
            "口语化表达：钱扣了→支付，快递没动→物流。"
        )
        data = {"content":new_content, "change_summary":"增加了口语映射和退款规则" if is_global else "添加了退款关键词判断", "changes":[{"location":"分类规则","before":"无","after":"新增规则","reason":"减少混淆"}]}
        return LLMResponse(content=json.dumps(data,ensure_ascii=False), usage=LLMUsage(input_tokens=600,output_tokens=400,model="mock"), parsed=data)

    def _mock_judge(self, messages) -> LLMResponse:
        user = messages[-1].get("content","") if len(messages) > 1 else ""
        score = 0.9 if ("Expected: payment" in user and "payment" in user) or ("Expected: refund" in user and "refund" in user) or ("Expected: logistics" in user and "logistics" in user) else 0.5
        data = {"score":score,"is_correct":score>=0.7,"reasoning":"Mock evaluation","errors":[]}
        return LLMResponse(content=json.dumps(data), usage=LLMUsage(input_tokens=200,output_tokens=100,model="mock"), parsed=data)

    async def close(self):
        pass
