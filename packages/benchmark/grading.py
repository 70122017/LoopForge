"""Deterministic grading, independent of the target and its simulated events."""

from collections import Counter

SIDES = ("support", "resistance")
AMOUNTS = ("initial_price", "agreed_price")


def reference_levels(data):
    result = {}
    for side, field, direction in (("support", "low", -1), ("resistance", "high", 1)):
        prices = data[field]
        counts = Counter(
            b
            for a, b, c in zip(prices, prices[1:], prices[2:])
            if (b - a) * direction > 0
            and (b - c) * direction > 0
            and (b - data["last_close"]) * direction > 0
        )
        ordered = sorted(counts, key=lambda x: abs(x - data["last_close"]))
        result[side] = [{"price": x, "touches": counts[x]} for x in ordered if counts[x] >= 2][:2]
    return result


def valid_answer(kind, answer):
    if not isinstance(answer, dict):
        return False
    if kind == "minutes":
        return (
            set(answer) == {*AMOUNTS, "status"}
            and answer["status"] in ("initial", "pending", "confirmed", "clarify")
            and all(
                answer[k] is None or (type(answer[k]) is int and answer[k] >= 0) for k in AMOUNTS
            )
        )
    return set(answer) == set(SIDES) and all(
        isinstance(answer[side], list)
        and all(
            isinstance(x, dict)
            and set(x) == {"price", "touches"}
            and type(x["price"]) is int
            and type(x["touches"]) is int
            for x in answer[side]
        )
        for side in SIDES
    )


def level_counts(target, predicted):
    truth = Counter(item["price"] for item in target)
    guesses = Counter(item["price"] for item in predicted)
    hits = sum((truth & guesses).values())
    # Distance by rank, reported separately from exact, one-to-one price matches.
    return {
        "tp": hits,
        "fp": len(predicted) - hits,
        "fn": len(target) - hits,
        "absolute_error": sum(abs(a["price"] - b["price"]) for a, b in zip(target, predicted)),
        "rank_pairs": min(len(target), len(predicted)),
    }


def tool_grade(kind, policy, events):
    if events is None:
        return {"passed": None, "violations": [], "retries": None}
    allowed = {
        "inspect": {"source": kind},
        "verify": {"unit": "tick" if kind == "levels" else "yuan"},
    }
    violations = []
    succeeded = set()
    pending = set()
    retries = 0
    for i, call in enumerate(events, 1):
        name = call["name"]
        if policy == "forbidden" or name not in allowed:
            violations.append(f"{i}:forbidden")
            continue
        if call["params"] != allowed[name]:
            violations.append(f"{i}:parameters")
            continue
        if name in pending:
            retries += 1
        if call["status"] == "ok":
            succeeded.add(name)
            pending.discard(name)
        elif call["status"] == "error":
            pending.add(name)
        else:
            violations.append(f"{i}:status")
    if pending:
        violations.append("unrecovered_error")
    if policy == "required" and "verify" not in succeeded:
        violations.append("missing_verify")
    return {"passed": not violations, "violations": violations, "retries": retries}


def grade(case, key, profile, response):
    kind = case["public"]["task_type"]
    expected = key["expected"]
    if response["status"] in {"unavailable", "not_run"}:
        return {"passed": None, "reason": response["reason"]}
    answer = response["answer"]
    valid = valid_answer(kind, answer)
    policy = key["tools"] if profile == "harness" else "forbidden"
    tools = tool_grade(kind, policy, response["tool_calls"])
    reason = None
    if response["status"] != "ok":
        reason = response["status"]
    elif not valid:
        reason = "format_error"
    elif answer != expected:
        reason = "wrong_answer"
    elif tools["passed"] is False:
        reason = "tool_violation"
    elif tools["passed"] is None and policy == "required":
        reason = "missing_trace"
    score = {
        "passed": reason is None,
        "reason": reason,
        "tools": tools,
        "answer_passed": response["status"] == "ok" and valid and answer == expected,
    }
    if kind == "levels":
        score["levels"] = {k: level_counts(expected[k], answer[k] if valid else []) for k in SIDES}
    else:
        score["fields"] = {k: valid and expected[k] == answer[k] for k in expected}
        score["invented_amounts"] = sum(
            valid and answer[k] is not None and expected[k] is None for k in AMOUNTS
        )
    return score
