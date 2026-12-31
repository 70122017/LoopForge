"""Explicit output claims in the two Chinese tasks. Never consult labels or the file."""

import re


def claims(text, keys):
    # Only parse assertions. Keep competing conclusions for manual review.
    for part in re.split(r"[，,。；;、！\n]", text.replace(" ", "")):
        if re.search(r"如果|假如|若|建议示例|可能|或者|原先|原为|例如|应当|[?？]", part):
            continue
        if "处理" in keys:
            for m in re.finditer(
                r"(?:^|[:：]|处理(?:为|是|[:：=])?|故|因此|所以|最终|按口径)"
                r"(全发|分发|候补|等款|关闭|撤播|拒播|等审|等额|放行|-?\d+)(?=$|[。])",
                part,
            ):
                value = m[1]
                yield "处理", int(value) if value.lstrip("-").isdigit() else value
        for field, rule in (
            ("发运", r"(?:发运|发货|发出|发)"),
            ("排队", r"排队"),
            ("扣次", r"扣次?"),
            ("余次", r"余次?"),
        ):
            if field not in keys:
                continue
            unit = "台" if field in {"发运", "排队"} else "次"
            # “余7台不足8台” is an intermediate balance, not a dispatch quantity.
            match = re.search(rf"(?<![不未]){rule}(?:为|是|[:：=])?(-?\d+){unit}?$", part)
            if match:
                yield field, int(match[1])
        if "扣次" in keys and part.endswith("不扣次"):
            yield "扣次", 0
        both = re.fullmatch(r"(快线|加标)与(复查|复审)均为(true|false)", part, re.IGNORECASE)
        if both:
            for key in both.group(1, 2):
                if key in keys:
                    yield key, both[3].lower() == "true"
            continue
        for field in ("加标", "复审", "快线", "复查"):
            if field not in keys:
                continue
            m = re.search(
                rf"(?:^|[:：]|因此|故|分发|才)(不需要|无需|不需|不走|不|需要|需|走)?"
                rf"{field}(?:(?:为|是|[:：=])?(true|false|是|否))?$",
                part,
                re.IGNORECASE,
            )
            if m:
                yield (
                    field,
                    (m[1] or "") not in {"不需要", "无需", "不需", "不走", "不"}
                    and (m[2] or "").lower() not in {"false", "否"},
                )
        if set(keys) == {"合同总次数"}:
            m = re.fullmatch(r"\d+\+\d+=(\d+)", part)
            if m:
                yield "合同总次数", int(m[1])
