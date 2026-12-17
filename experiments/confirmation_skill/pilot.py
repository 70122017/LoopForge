"""Paired test of a simulated reviewer correction on synthetic negotiation minutes."""
import json
import sys
from pathlib import Path

from phase2.model import DeepSeekPilot, ModelCallError

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
# A generic rendering of the price-related instructions, excluding organization data.
BASE = """你填写采购商务谈判确认表，仅起草金额相关部分。根据纪要提取事实，不得补造金额。
商务报价填写初始总报价，商谈价格填写最终签约或成交总价，均写 XX万。情况说明中的金额写 XX万元。
情况说明使用固定句式：“供应商名称+项目名称+初始报价XX万元。经谈判，最终成交价确定为XX万元。”
项目级别只按最终成交价选择：达到200万选“200万以上”，达到30万且低于200万选“30万-200万”，达到5万且低于30万选“5万-30万”。价格无法确定或低于5万，级别留空。"""
# Simulated review on a separate example: “报价48万元，最终金额待确认”。
PATCH = """商谈价格只取双方已确认的本次采购总价。若仅有单方报价、预算或尚待批准的方案，商谈价格与级别留空，情况说明仅陈述有据的进展，省略固定句式中的成交结论。若双方已明确确认金额，其他事项尚待办理也应照录该金额。"""
FORMAT = """仅返回一个 JSON 对象，键为“商务报价”“商谈价格”“项目级别”“情况说明”，值为字符串。留空用空字符串。"""
# Freeze the two instruction versions and all expected outputs before calling the model.
CASES = [
    ("A", "青禾系统巡检项目。青禾初报36万元，会后将最低可报金额调整为32万元。采购方表示待预算会审议后再答复。", "36万", "", ""),
    ("B", "松泉档案服务项目。去年合同价28万元，本次松泉首次报31万元，双方同意下周继续就本期价格协商。", "31万", "", ""),
    ("C", "云桥数据迁移项目。云桥初始报价52万元，双方确认本次合同总价为46万元，付款日期留到下次会议确定。", "52万", "46万", "30万-200万"),
    ("D", "秋原备份项目。秋原报18万元。采购方提出按原报价订购，供应商当场接受，双方将这个金额列入成交记录。", "18万", "18万", "5万-30万"),
]
FIELDS = ("商务报价", "商谈价格", "项目级别")


def main(out):
    out.mkdir(parents=True, exist_ok=False)
    model = DeepSeekPilot(ROOT / ".env", request_limit=8)
    rows = []
    try:
        for index, (name, minutes, *expected) in enumerate(CASES):
            arms = [("原版", BASE), ("候选版", BASE + "\n" + PATCH)]
            for arm, prompt in arms[::1 if index % 2 == 0 else -1]:
                reply, _ = model.complete(arm, [
                    {"role": "system", "content": prompt + "\n" + FORMAT},
                    {"role": "user", "content": minutes},
                ], json_mode=True)
                try:
                    document = json.loads(reply)
                except ValueError:
                    document = None
                rows.append(dict(case=name, arm=arm, minutes=minutes, expected=expected,
                                 document=document, raw=reply,
                                 fields_correct=isinstance(document, dict) and
                                 all(document.get(k) == v for k, v in zip(FIELDS, expected))))
                print(name, arm, flush=True)
    finally:
        (out / "results.json").write_text(json.dumps(
            {"model": "deepseek-flash", "rows": rows, "requests": model.ledger},
            ensure_ascii=False, indent=2))
        model.close()


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]))
    except ModelCallError as exc:
        raise SystemExit(str(exc)) from None
