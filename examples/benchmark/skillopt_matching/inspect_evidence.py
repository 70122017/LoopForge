"""回放三单六轮，检查优化模型实际收到的证据。无在线入口，不改选稿。"""

import asyncio
import json
from collections import Counter, defaultdict
from unittest.mock import patch

from packages.benchmark import skillopt_matching as trial
from packages.benchmark.materials import canonical, load
from packages.benchmark.three_way_match import DATA, oracle
from packages.optimizers.reflection import _features


def repeated_line(order):
    """同一张发票是否多次引用同一订单行。"""
    lines = [row[0] for row in order[-1]]
    return len(lines) != len(set(lines))


async def replay_prompts(record):
    """在回放计费器校验请求时旁听。仍由原程序校验全部请求和结果摘要。"""
    prompts = defaultdict(list)
    original = trial.ContinuationMeter.send

    async def observe(meter, arm, role, allowed, request, send):
        if meter.replay is None:
            raise RuntimeError("只允许使用历史回执")
        if role == "optimizer":
            text = json.loads(request.content)["messages"][1]["content"]
            prompts[meter.run.current_round].append((len(meter.receipts) + 1, text))
        return await original(meter, arm, role, allowed, request, send)

    with patch.object(trial.ContinuationMeter, "send", observe):
        await trial.review(record, trial.extended_plan())
    return prompts


def contrasts(requests):
    """只数错题一侧，避免把附在正确对照上的副本再算一遍。"""
    pairs = {}
    for number, text in requests:
        for line in text.splitlines():
            if not line.startswith("Development pair "):
                continue
            pair = json.loads(line.removeprefix("Development pair "))
            if pair["this"] == pair["failure"]:
                if pair["this"] in pairs:
                    raise ValueError("同轮错题重复出现，需重新核对请求结构")
                pairs[pair["this"]] = (number, pair)
    return pairs


async def main():
    record = load(trial.archive("extend", True))
    prompts = await replay_prompts(record)
    print("回放通过，总回执", len(record["receipts"]), "改稿请求", sum(map(len, prompts.values())))
    orders = {f"D{i}": order for i, order in enumerate(load(DATA / "train.json"), 1)}
    answers = {
        (row["round"], f"D{int(row['case'][1:])}"): json.loads(row["content"])
        for row in record["receipts"]
        if row["role"] == "target" and row["case"].startswith("D")
    }
    attempts = record["result"]["trace"]["attempts"]
    for step in attempts:
        r = step["round"]
        parent = step["parent_candidate_id"] or 0
        pairs = contrasts(prompts[r])
        if set(pairs) != set(step["pairs"]):
            raise ValueError("请求中可见的错题与存档不同")
        for key, (_, pair) in pairs.items():
            if pair["control"] != step["pairs"][key]["control"]:
                raise ValueError("请求中的对照与存档不同")
            if json.loads(pair["failed_output"]) != answers[parent, key]:
                raise ValueError("错例与当前父稿实际回答不同")
        good = {
            k
            for k in orders
            if trial.GRADER.grade(canonical(answers[parent, k]), canonical(oracle(orders[k])))[0]
        }
        controls = Counter(p["control"] for _, p in pairs.values())
        print(
            f"第{r}轮 父稿{parent} 正确题中含重复订单行 {sum(repeated_line(orders[k]) for k in good)}"
            f"/{len(good)} 对照分布 {dict(controls)}"
        )

    # 先看词面相似度能否识别同一订单行被重复申请。
    questions = {f"D{i}": c["question"] for i, c in enumerate(trial.cases("train"), 1)}
    print("D14 和 D02 的特征集合相同", _features(questions["D14"]) == _features(questions["D2"]))
    print("两题发票中的订单行", [[line[0] for line in orders[k][-1]] for k in ("D14", "D2")])

    # 只使用开发题的字段差异。校验结构的标记不算业务字段。
    for key, order in orders.items():
        expected = canonical(oracle(order))
        old, new = [
            {
                field
                for field in trial.GRADER.passed_checks(canonical(answers[r, key]), expected)
                if field.endswith(("/units", "/gap", "/reason"))
            }
            for r in (1, 3)
        ]
        if old != new:
            print(f"第三稿相对第一稿 {key} 修复 {sorted(new - old)} 退化 {sorted(old - new)}")

    # 区分第三稿答过什么、第四轮看到了什么、下一轮从谁继续。
    n, pair = contrasts(prompts[4])["D16"]
    print("第三稿 D16 F3", answers[3, "D16"]["F3"])
    print(f"第四轮请求 #{n} D16 F3", json.loads(pair["failed_output"])["F3"])
    print("D16 F3 标准答案", json.loads(pair["expected"])["F3"])
    print("第四轮含第三轮拒绝记录", any("Step 3 — REJECT" in t for _, t in prompts[4]))
    print("第四轮改稿请求正文出现 203", any("203" in t for _, t in prompts[4]))
    print(
        "第 2 到 6 轮使用的开发执行批次数",
        len({tuple(s["development_execution_ids"]) for s in attempts[1:]}),
    )


if __name__ == "__main__":
    asyncio.run(main())
