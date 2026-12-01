"""Quick Prompt Test — test a prompt against test cases and get results.

Minimal one-command script to evaluate a prompt without running the full GEPA loop.

Usage:
    python scripts/quick_test.py

Then edit the PROMPT and TEST_CASES below to test your own prompt.
"""

import asyncio
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ═══════════════════════════════════════════════════════════
#  修改这里：粘贴你要测试的 Prompt 和测试用例
# ═══════════════════════════════════════════════════════════

PROMPT = """
你是一个客服工单分类助手。请阅读用户的描述，判断工单类型，并返回分类结果。
可选类型包括：账号、支付、物流、退款、其他。
"""

TEST_CASES = [
    # (用户问题, 期望答案)
    ("钱扣了但是订单没成功", "payment"),
    ("买错了怎么把钱退回来", "refund"),
    ("我的快递三天都没动", "logistics"),
    ("账号登不上去了", "account"),
    ("付了两次款怎么办", "payment"),
    ("申请退货退款", "refund"),
    ("物流显示签收但我没收到", "logistics"),
    ("密码忘记了怎么重置", "account"),
]

# ═══════════════════════════════════════════════════════════


async def main():
    from packages.adapters.mock_adapter import MockAdapter
    from packages.adapters.protocol import AdapterRequest
    from packages.evaluation.judge import Judge

    print("=" * 60)
    print("  LoopForge — Quick Prompt Test")
    print("=" * 60)
    print()
    print("Prompt:")
    print("  " + PROMPT.strip().replace(chr(10), chr(10) + "  "))
    print()
    print("Test cases: " + str(len(TEST_CASES)))
    print()

    # Use Mock Adapter (replace with HttpAdapter for real API)
    adapter = MockAdapter(failure_rate=0.0)
    judge = Judge()

    results = []
    correct = 0

    for i, (question, expected) in enumerate(TEST_CASES):
        req = AdapterRequest(
            run_id="quick_test",
            case_id=str(i + 1),
            artifact_type="prompt",
            artifact_content=PROMPT,
            input={"question": question},
        )

        resp = await adapter.execute(req)

        # Evaluate
        verdict = judge._heuristic_evaluate(question, resp.answer or "", expected)

        if verdict.is_correct:
            correct += 1

        results.append({
            "case": i + 1,
            "question": question,
            "expected": expected,
            "answer": resp.answer,
            "correct": verdict.is_correct,
            "score": verdict.score,
            "latency_ms": round(resp.latency_ms, 1),
        })

        status = "PASS" if verdict.is_correct else "FAIL"
        print("  [{}] Q: {}".format(status, question))
        print("       Expected: {}  |  Got: {}  |  Score: {:.1f}".format(
            expected, resp.answer, verdict.score))

    # Summary
    accuracy = correct / len(TEST_CASES) * 100
    avg_latency = sum(r["latency_ms"] for r in results) / len(results)

    print()
    print("=" * 60)
    print("  RESULTS")
    print("=" * 60)
    print("  Accuracy:     {:.1f}% ({}/{})".format(accuracy, correct, len(TEST_CASES)))
    print("  Avg latency:  {:.1f}ms".format(avg_latency))
    print("  Score distribution:")

    scores = [r["score"] for r in results]
    print("    1.0 (perfect):   {}".format(sum(1 for s in scores if s >= 1.0)))
    print("    0.8 (mostly ok): {}".format(sum(1 for s in scores if 0.7 <= s < 1.0)))
    print("    0.5 (partial):   {}".format(sum(1 for s in scores if 0.3 <= s < 0.7)))
    print("    0.0 (wrong):     {}".format(sum(1 for s in scores if s < 0.3)))

    # Failed cases detail
    failed = [r for r in results if not r["correct"]]
    if failed:
        print()
        print("  Failed cases:")
        for f in failed:
            print("    Case " + str(f["case"]) + ": " + str(f["question"]))
            print("      Expected: {}  |  Got: {}".format(f["expected"], f["answer"]))

    print()


if __name__ == "__main__":
    asyncio.run(main())
