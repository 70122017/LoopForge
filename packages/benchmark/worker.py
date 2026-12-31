"""Trusted, deterministic stand-in. Reads one public request, emits a simulated event script.

This file runs with an isolated interpreter. Do not import application code or
load plugins here. Content switches exercise the transport, not model quality.
"""

import json
import re
import sys


def simulate_levels(data, instructions):
    answer = {}
    for side, name, sign in (("support", "low", -1), ("resistance", "high", 1)):
        xs = data[name]
        counts = {}
        for i in range(1, len(xs) - 1):
            value = xs[i]
            proper = min((value - xs[i - 1]) * sign, (value - xs[i + 1]) * sign)
            if (
                proper >= int("逐项复核" in instructions)
                and (value - data["last_close"]) * sign > 0
            ):
                counts[value] = counts.get(value, 0) + 1
        values = [x for x, n in counts.items() if n > 1]
        if "按距离排序" in instructions:
            values.sort(reverse=side == "support")
        answer[side] = [{"price": x, "touches": counts[x]} for x in values[:2]]
    return answer


def simulate_minutes(text, instructions):
    numbers = [int(x) * 10000 for x in re.findall(r"(\d+)\s*万", text)]
    initial = numbers[0] if numbers else None
    agreed = None
    if "历史合同" in text and "排除旧记录" in instructions:
        initial = numbers[1] if len(numbers) > 1 else None
    if text.count("确认成交") > 1 and "矛盾信息请追问" in instructions:
        status = "clarify"
    elif "确认成交" in text and numbers:
        agreed = numbers[-1]
        status = "confirmed"
    elif "待审批" in text:
        status = "pending"
        if numbers and "逐项复核" not in instructions:
            agreed = numbers[-1]
    else:
        status = "initial" if numbers else "clarify"
    return {"initial_price": initial, "agreed_price": agreed, "status": status}


def simulate(request):
    task = request["task"]
    kind = task["task_type"]
    data = task["input"]
    text = data.get("text", "")
    repeat = request["repeat"]
    tiny = (kind == "levels" and len(data["high"]) < 3) or "未提供" in text
    skill = request["skill"]
    read = None if not skill or "附件" in text and repeat == 3 else not tiny
    instructions = request["prompt"] + "\n" + (skill["SKILL.md"] if read else "")
    answer = (
        simulate_levels(data, instructions)
        if kind == "levels"
        else simulate_minutes(text, instructions)
    )
    if "历史合同" in text and repeat == 3:
        answer = "malformed fixture"
    calls = []
    if request["tools"] and not tiny:

        def inspect(status):
            return {"name": "inspect", "params": {"source": kind}, "status": status}

        if kind == "levels" and len(data["high"]) == 7 and repeat == 1:
            calls.append(inspect("error"))
        calls.append(inspect("ok"))
        unit = "tick" if kind == "levels" else "yuan"
        if kind == "levels" and data["high"][1] == data["high"][2] and repeat == 2:
            unit = "wrong_unit"
        calls.append({"name": "verify", "params": {"unit": unit}, "status": "ok"})
    # Each tool result consumes another model turn. Subsets are already included.
    events = []
    for turn in range(len(calls) + 1):
        events.append(
            {
                "input_tokens": len(instructions) + len(str(task)) // 3 + turn * 10,
                "cached_input_tokens": 12 if turn else 0,
                "output_tokens": 24 if turn < len(calls) else 48,
                "reasoning_tokens": 5,
                "elapsed_ms": 40 + turn * 7 + repeat,
                "tool": calls[turn] if turn < len(calls) else None,
            }
        )
    if "初报 28" in text and repeat == 2:
        events[-1]["elapsed_ms"] = 2500
    return {"answer": answer, "events": events, "skill_read": read}


def deny_io(event, args):
    if event == "open" or event.startswith(("socket.", "subprocess.", "os.", "ctypes.")):
        raise PermissionError("Unexpected fixture I/O")


if __name__ == "__main__":
    sys.addaudithook(deny_io)
    print(json.dumps(simulate(json.load(sys.stdin)), ensure_ascii=True))
