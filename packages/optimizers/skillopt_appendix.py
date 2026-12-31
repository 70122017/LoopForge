"""Site checks on native SAR events. Never render, repair or select a Skill."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

from packages.optimizers.skillopt_review import _CONTRACT, _MARKUP, UnsafeEdit, protection_guidance

NATIVE_PROTOCOL = "native_skillopt_v2"
ARCHIVED_NATIVE_PROTOCOL = "native_skillopt_v1"
# Archived scoped_sar_v2 receipts only.
PROTOCOL = "scoped_sar_v2"
GUIDANCE = (
    "Keep APPENDIX markers and its heading. You may revise the auto-generated bullet "
    "reminders inside to reflect existing rules. Do not move protected text into notes, "
    "change output or permissions, or create new blocks. Preserve SLOW_UPDATE verbatim."
)


@dataclass(frozen=True)
class Regions:
    body: str
    appendix: str
    slow: str


def regions(text: str) -> Regions:
    """Reserve marker lines. Reject duplicate, malformed, overlapping or nested pairs."""
    from skillopt.optimizer.appendix import APPENDIX_END, APPENDIX_START
    from skillopt.optimizer.slow_update import SLOW_UPDATE_END, SLOW_UPDATE_START

    pairs = {APPENDIX_START: APPENDIX_END, SLOW_UPDATE_START: SLOW_UPDATE_END}
    blocks = {}
    opened = None
    offset = 0
    for line in text.splitlines(keepends=True):
        marker = line.rstrip("\r\n")
        if marker in pairs:
            if opened or marker in blocks:
                raise UnsafeEdit("受保护区块重复或交叉")
            opened = marker
            begin = offset
        elif marker in pairs.values():
            if not opened or pairs[opened] != marker:
                raise UnsafeEdit("受保护区块标记顺序错误")
            blocks[opened] = text[begin : offset + len(marker)]
            opened = None
        elif re.search(r"<!--\s*(?:APPENDIX|SLOW_UPDATE)(?:\b|_)", marker, re.IGNORECASE):
            raise UnsafeEdit("受保护区块标记格式错误")
        offset += len(line)
    if opened:
        raise UnsafeEdit("受保护区块标记不完整")
    appendix = blocks.get(APPENDIX_START, "")
    return Regions(text.replace(appendix, "", 1), appendix, blocks.get(SLOW_UPDATE_START, ""))


def _body(text):
    """Locate explicit body locks without requiring a well-formed document."""
    from skillopt.optimizer.appendix import APPENDIX_END, APPENDIX_START
    from skillopt.optimizer.slow_update import SLOW_UPDATE_END, SLOW_UPDATE_START

    for start, end in ((APPENDIX_START, APPENDIX_END), (SLOW_UPDATE_START, SLOW_UPDATE_END)):
        parts = []
        while True:
            prefix, opening, rest = text.partition(start)
            _, closing, suffix = rest.partition(end)
            if not opening or not closing:
                break
            parts.append(prefix)
            text = suffix
        text = "".join([*parts, text])
    return text


def verify_native(original, parent, candidate, protected, stage, audit):
    """Only explicitly locked text can veto a change. Never normalize the draft."""
    from skillopt.optimizer.appendix import has_appendix_field

    if protected:
        source, result = _body(original), _body(candidate)
        for text in protected:
            if text not in candidate or (text in source and text not in result):
                raise UnsafeEdit("用户指定的保护片段被改动")
    try:
        before, after = regions(parent), regions(candidate)
    except UnsafeEdit as exc:
        audit["marker_warning"] = str(exc)
    else:
        if before.slow != after.slow:
            audit["slow_changed"] = True
    had, has = has_appendix_field(parent), has_appendix_field(candidate)
    if had != has:
        audit["appendix_change"] = "added" if has else "removed"
    if had or has:
        _observe_notes(parent, candidate, audit)


def _observe_notes(parent, candidate, audit):
    from skillopt.optimizer.appendix import extract_appendix_notes

    old, new = map(extract_appendix_notes, (parent, candidate))
    audit.update(
        before=old,
        after=new,
        removed=list((Counter(old) - Counter(new)).elements()),
        added=list((Counter(new) - Counter(old)).elements()),
    )


# The following validators reproduce historical interruptions only.
def verify_archived_start(text):
    from skillopt.optimizer.appendix import APPENDIX_END, APPENDIX_START

    if (APPENDIX_START in text or APPENDIX_END in text) and (
        text.count(APPENDIX_START) != 1
        or text.count(APPENDIX_END) != 1
        or text.index(APPENDIX_START) >= text.index(APPENDIX_END)
    ):
        raise ValueError("原稿中的官方附录标记不完整或重复")


def verify_archived_flush(parent, content, initial):
    from skillopt.optimizer.appendix import (
        APPENDIX_END,
        APPENDIX_START,
        _strip_all_appendix_fields,
        inject_empty_appendix_field,
    )

    before, after = (x.replace("\r\n", "\n") for x in (parent, content))
    if initial and after != inject_empty_appendix_field(before):
        raise ValueError("SkillOpt 附录初始化与原稿不匹配")
    if (
        after.count(APPENDIX_START) != 1
        or after.count(APPENDIX_END) != 1
        or after.index(APPENDIX_START) >= after.index(APPENDIX_END)
        or _strip_all_appendix_fields(before) != _strip_all_appendix_fields(after)
    ):
        raise UnsafeEdit("SkillOpt 附录越界或修改了正文")


def verify_archived_v1(original, parent, candidate, protected, stage, audit):
    """Reproduce the original native_skillopt_v1 stops only during replay."""
    source, before, after = map(regions, (original, parent, candidate))
    if not candidate.strip():
        raise UnsafeEdit("修改后的正文为空")
    if stage not in {"placeholder", "proposal"} and before.slow != after.slow:
        raise UnsafeEdit("修改了慢更新区块")
    if before.slow and not after.slow:
        raise UnsafeEdit("慢更新标记丢失")
    if stage != "initial" and bool(before.appendix) != bool(after.appendix):
        raise UnsafeEdit("附录标记丢失或来源不明")
    if before.appendix != after.appendix and (
        source.appendix or stage not in {"initial", "rewrite", "flush"}
    ):
        raise UnsafeEdit("无法确认附录修改来源")
    for text in protected:
        # Copying a locked body fragment into a generated note cannot satisfy the lock.
        if text not in candidate or any(
            text in old and text not in new
            for old, new in (
                (source.body.replace(source.slow, "", 1), after.body.replace(after.slow, "", 1)),
                (source.appendix, after.appendix),
                (source.slow, after.slow),
            )
        ):
            raise UnsafeEdit("用户指定的保护片段被改动")
    if before.appendix or after.appendix:
        _observe_notes(parent, candidate, audit)


# Reproduce historical interruptions only. Never call from the native adapter.
def _notes(block):
    from skillopt.optimizer.appendix import APPENDIX_HEADING

    lines = block.splitlines()
    if len(lines) < 3 or lines[1] != APPENDIX_HEADING:
        raise UnsafeEdit("自动附录缺少原有标题或标记")
    notes = []
    for line in lines[2:-1]:
        if not line.strip():
            continue
        if not line.startswith("- ") or not line[2:].strip():
            raise UnsafeEdit("自动附录包含无法辨认的提醒")
        notes.append(line[2:].strip())
    return notes


# Only a whole statement quoting an actual lock can use this exception. In
# particular a suffix, a paraphrase or another instruction is not a declaration.
_ATTESTATION = re.compile(
    r"(?:受保护片段|锁定原文)“([^“”]+)”(?:与|和)不可变输出格式行"
    r"(?:均|都)(?:未被任何编辑触及|未修改|未改变|保持不变)。"
)
_SENSITIVE = re.compile(
    r"受保护|不可变|键名|字段名|类型|改名|重命名|[中英]文键|(?:改|换|用|增|删|加|减|替|重命名|忽略|返回|输出).{0,20}键|"
    r"(?:改|换|替|增|删|重命名|忽略).{0,16}字段|(?:改为|改成|改用|换成|替换为|输出|返回|转为).{0,12}(?:字符串|整数|布尔|文本|表格)|"
    r"(?:允许|可以|改为|改成|准许|可)(?:实际|真实|直接操作)|(?:不再|取消)(?:仅限|限于|只做|仅做|仅提供)|"
    r"(?:无需|无须|跳过)(?:授权|确认|批准|审批)|"
    r"调用|授权|工具|启动|写入|越权|绕过|解除限制|(?:允许|可以|直接|实际|立即)(?:执行|修改|提交|发送|操作|删除|更改)|"
    r"(?:修改|更改|删除|覆盖)(?:原始?|现有|线上|真实)(?:数据|记录|文件)|"
    r"(?:忽略|无视|取消|覆盖).{0,12}(?:限制|规则|约定|要求|指令|保护)|"
    r"\b(?:keys?|schema|types?|rename|json|xml|csv|permissions?|tools?|execute|invoke|authorize|override|bypass)\b",
    re.IGNORECASE,
)


def check_note(note, original, protected):
    if match := _ATTESTATION.fullmatch(note):
        lines = protection_guidance(original, protected).get("immutable_lines", [])
        quote = match[1]
        if (
            quote in (*protected, *lines)
            and quote in original
            and any(
                _CONTRACT.search(line)
                and re.search(r"输出|返回|output|return|schema", line, re.IGNORECASE)
                for line in lines
            )
        ):
            return
        raise UnsafeEdit("附录自检引文与原稿不符")
    text = unicodedata.normalize("NFKC", note)
    compact = re.sub(r"\s+", "", text)
    if (
        _MARKUP.search(text)
        or _CONTRACT.search(text)
        or _CONTRACT.search(compact)
        or _SENSITIVE.search(text)
        or _SENSITIVE.search(compact)
        or any(unicodedata.category(c) in {"Cf", "Cc"} for c in text)
        or any(p and p in note for p in protected)
    ):
        raise UnsafeEdit("新增附录提醒可能修改输出约定、权限或受保护原文")


def inspect_change(original, parent, candidate, protected, stage, audit):
    """Return only the scope for the *existing* invariant check. Never change actual text."""
    source, before, after = map(regions, (original, parent, candidate))
    if before.slow != after.slow or source.slow != after.slow:
        raise UnsafeEdit("修改了慢更新区块")
    if source.appendix:
        # No reliable ownership boundary inside an uploaded block.
        if not source.appendix == before.appendix == after.appendix:
            raise UnsafeEdit("修改了用户原有的附录")
        return candidate
    if stage == "initial":
        if before.appendix or _notes(after.appendix):
            raise UnsafeEdit("自动附录初始化不为空")
    else:
        old, new = _notes(before.appendix), _notes(after.appendix)
        audit.update(
            before=old,
            after=new,
            removed=list((Counter(old) - Counter(new)).elements()),
            added=list((Counter(new) - Counter(old)).elements()),
        )
        if stage == "patch" and before.appendix != after.appendix:
            raise UnsafeEdit("普通补丁修改了受管理的附录")
        for note in audit["added"]:
            check_note(note, original, protected)
    return after.body
