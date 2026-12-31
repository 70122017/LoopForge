"""Read-only checks on SkillOpt 0.2.0's native suggestion and rewrite protocol."""

import difflib
import hashlib
import json

from packages.optimizers.skillopt_review import UnsafeEdit


def matches(proposals, pool):
    # Do not use Patch identities (op, target, content) on suggestion dictionaries.
    # Upstream can add bookkeeping to a suggestion without changing its instructions.
    def identity(item):
        return {
            k: v
            for k, v in item.items()
            if k not in {"source_type", "support_count", "merge_level"}
        }

    return [[i for i, v in enumerate(pool) if identity(v) == identity(p)] for p in proposals]


def selection(attempt, event):
    indices = event["selected_indices"]
    pool = attempt["merged_suggestions"]
    if (
        any(type(i) is not int or i < 0 or i >= len(pool) for i in indices)
        or [pool[i] for i in indices] != event["suggestions"]
    ):
        raise ValueError("SkillOpt 重写建议与官方排序不一致")
    attempt["selected_suggestions"] = event["suggestions"]
    attempt["reasoning"] = event["reasoning"]
    ranked = any(c["stage"] == "ranking" for c in attempt["calls"])
    attempt["ranking"] = {
        "mode": (
            "not_required" if not ranked else "ranked" if event["ranking_details"] else "fallback"
        ),
        "details": event["ranking_details"],
        "selected_indices": indices,
    }


def check_payload(user, parent, attempt):
    """Check the actual native message, including full text, order and metadata."""
    items = attempt["selected_suggestions"]
    prefix = (
        f"## Current Skill\n{parent}\n\n"
        f"## Selected Revise Suggestions ({len(items)} total)\n"
        + json.dumps(items, ensure_ascii=False, indent=2)
        + "\n\n"
    )
    if not items or not user.startswith(prefix):
        raise ValueError("SkillOpt 全文重写缺失工作稿或选中建议")


def summary(parent, event):
    text = event["content"]
    return {
        "change_summary": event["change_summary"],
        "reasoning": event["reasoning"],
        "parent_sha256": hashlib.sha256(parent.encode()).hexdigest(),
        "candidate_sha256": hashlib.sha256(text.encode()).hexdigest() if text is not None else None,
        "diff": "\n".join(
            difflib.unified_diff(
                parent.split("\n"),
                text.split("\n"),
                fromfile="working",
                tofile="candidate",
                lineterm="",
            )
        )
        if text is not None
        else "",
    }


def check_regions(parent, candidate):
    """Only the dedicated native stages may change these managed fields."""
    from skillopt.optimizer.appendix import APPENDIX_END, APPENDIX_START
    from skillopt.optimizer.slow_update import SLOW_UPDATE_END, SLOW_UPDATE_START

    def block(text, start, end):
        if start not in text and end not in text:
            return None
        if text.count(start) != 1 or text.count(end) != 1 or text.index(start) >= text.index(end):
            raise UnsafeEdit("全文重写包含不完整或重复的受保护区块")
        return text[text.index(start) : text.index(end) + len(end)]

    for start, end in [(APPENDIX_START, APPENDIX_END), (SLOW_UPDATE_START, SLOW_UPDATE_END)]:
        if block(parent, start, end) != block(candidate, start, end):
            raise UnsafeEdit("全文重写改变了官方管理的附录或慢更新区块")
