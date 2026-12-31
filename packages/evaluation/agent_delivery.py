"""Optional agent guidance and observable delivery checks. No model or grading dependencies."""

import hashlib
import itertools
import json
import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Guidance:
    route: bool = False
    readback: bool = False

    def prompt(self):
        lines = []
        if self.route:
            lines.append(
                "先读取输入并等待读取结果。根据用户要完成的操作和交付字段，对照可用技能的适用范围再决定是否调用。主题相近本身不足以判定适用。"
            )
        if self.readback:
            lines.append(
                "写入后用 read 重新读取 result.json。对照任务和输入核对字段、类型与数值。有误请改写并再次回读。仅按最后回读的文件给出最终回复，无法核对时说明原因。"
            )
        return "\n".join(lines)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def inspect_file(raw, file_sha, reply, extract):
    """Compare explicit claims to a digest-verified artifact. Never infer business correctness."""

    def unique(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError("duplicate keys")
        return dict(pairs)

    def invalid_number(token):
        raise ValueError("non-finite number")

    if not isinstance(raw, str) or not file_sha:
        return {"status": "unverified"}
    if digest(raw) != file_sha:
        return {"status": "digest_mismatch"}
    try:
        obj = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_number)
    except (ValueError, RecursionError):
        obj = None
    if (
        not isinstance(obj, dict)
        or not obj
        or len(raw.encode()) > 4096
        or any(
            isinstance(v, (list, dict)) or (isinstance(v, float) and not math.isfinite(v))
            for v in obj.values()
        )
    ):
        return {"status": "invalid_file"}

    info = {"file_sha256": file_sha, "file": obj}
    if not reply or not reply.strip():
        return {**info, "status": "missing_reply"}
    values, uncertain = extract(reply, obj.keys())
    conflicts = {
        key: {"file": obj.get(key), "reply": value}
        for key, value in values.items()
        if key not in obj or type(obj[key]) is not type(value) or obj[key] != value
    }
    if conflicts:
        status = "conflict"
    elif uncertain:
        status = "ambiguous"
    elif not values:
        status = "no_claim"
    elif values.keys() != obj.keys():
        status = "partial_match"
    else:
        status = "full_match"
    return {
        **info,
        "status": status,
        "conflicts": conflicts,
        "ambiguous": sorted(uncertain),
        "unstated": sorted(obj.keys() - values.keys() - uncertain),
    }


def inspect_actions(events, turns, uid, *, skill_available, observed_reads=None):
    """Turn numbers refer to assistant messages, not the order tools finish within them."""
    if not turns or len(events) != len(turns):
        raise ValueError("missing action evidence")
    last = 0
    reads = []
    writes = []
    checks = []
    attempts = []
    loaded = []
    for index, (e, (name, turn)) in enumerate(zip(events, turns, strict=True)):
        if e["tool"] != name or type(turn) is not int or turn < max(1, last):
            raise ValueError("action sequence mismatch")
        last = turn
        ok = e["success"] and e["allowed"]
        if name == "skill":
            if not skill_available or not e.get("target"):
                raise ValueError("unexpected skill")
            attempts.append(turn)
            if ok:
                if not e.get("body_verified"):
                    raise ValueError("unverified skill")
                loaded.append(turn)
        elif ok and name == "read" and e.get("file") == f"input/{uid}/request.json":
            reads.append(turn)
        elif ok and name == "read" and e.get("file") == "result.json":
            checks.append((turn, index))
        elif ok and name == "write" and e.get("file") == "result.json":
            writes.append((turn, e.get("content")))
    if not skill_available:
        route = None
    else:
        timing = "not_attempted"
        if attempts:
            if not reads:
                timing = "no_input_read"
            elif attempts[0] < reads[0]:
                timing = "before_input"
            elif attempts[0] == reads[0]:
                timing = "same_message"
            else:
                timing = "after_input"
        route = {
            "attempts": len(attempts),
            "loads": len(loaded),
            "timing": timing,
            "loaded_before_write": bool(loaded and writes and loaded[0] < writes[-1][0]),
        }
    final = writes[-1][1] if writes else None
    if not writes:
        state = "no_write"
    elif not checks:
        state = "not_read"
    elif checks[-1][0] <= writes[-1][0]:
        state = "stale_or_simultaneous"
    else:
        checksum = (observed_reads or {}).get(str(checks[-1][1]))
        if not checksum or not isinstance(final, str):
            state = "unverified"
        else:
            # The read tool numbers lines and strips one final line ending.
            state = "verified" if checksum == digest(final.removesuffix("\n")) else "different"
    return {
        "route": route,
        "readback": state,
        "writes": len(writes),
        "reads": len(checks),
        "changed_after_read": any(
            t1 < t < t2 and v1 != v2
            for (t1, v1), (t2, v2) in itertools.pairwise(writes)
            for t, _ in checks
        ),
    }, final


def routing_label(route, positive):
    """Join a reference label only after observing the workflow."""
    if route is None:
        return None
    if type(positive) is not bool:
        raise ValueError("missing routing label")
    if route["loads"]:
        return "loaded" if positive else "false_trigger"
    return "missed" if positive else "not_triggered"
