"""Opt-in G05a repair of a rejected instruction, with a paired development trial."""

from __future__ import annotations

import json
import re

from packages.optimizers.instruction_evolution import (
    EDITOR,
    Evolution,
    Patch,
    apply_patch,
    compare,
    feedback,
)

BOUNDARY = """对照上一稿实际修好的案例与被改错的案例。找出执行时能从输入直接观察到的区别。
在 replace 中写清触发动作的条件，以及什么情况下维持原行为。保留已有的其他有效修复。
在 prediction 中逐字引用 replace 里体现这一区别的短句，说明它分别如何影响两类输入。
若材料不足以区分两类输入，返回 no_change。不要编造例外或复述样例编号作为业务规则。"""
BOUNDARY_EDITOR = EDITOR + "\n" + BOUNDARY


def _transition(before, after, field, enum_fields):
    """Only compare actual boolean or declared categorical transitions, never amounts."""
    a, b = before["actual"], after["actual"]
    if not isinstance(a, dict) or not isinstance(b, dict):
        return None
    start, end = a.get(field), b.get(field)
    if type(start) is not type(end) or start == end:
        return None
    if type(start) is bool or (field in enum_fields and isinstance(start, str)):
        return start, end
    return None


def repair_feedback(task, cases, parent, failed, patch, *, attempt, enum_fields=()):
    """Derive local evidence from P and F executions. F is never the editable parent."""
    if any(c.partition != "dev" for c in cases):
        raise ValueError("仅支持开发案例")
    packet = feedback(task, cases, parent, attempt, None)
    groups = packet["groups"]
    region = apply_patch(task, cases, parent, Patch.model_validate(patch), groups)
    if region != failed.region or task.render(region) != failed.text:
        raise ValueError("失败稿与补丁不一致")
    delta = compare(parent, failed, task.critical)
    damaged = set(delta["regressed"]) | set(delta["critical_losses"])
    if not damaged:
        raise ValueError("没有可分析的受损行为")
    changes = delta["changes"]
    rows = parent.rows
    for group in groups:
        field = group["field"]
        group["repaired_ids"] = [
            i for i in group["ids"] if field in changes.get(i, {}).get("fixed", [])
        ]
        group["counterexamples"] = []

    harm, links = {}, []
    for case in cases:
        i = case.ident
        if i not in damaged:
            continue
        before, after = rows[i], failed.rows[i]
        harm[i] = {
            "before": before["actual"],
            "after": after["actual"],
            "expected": case.expected,
        }
        lost = changes.get(i, {}).get("lost", [])
        if after["format_error"] and not before["format_error"]:
            links.append({"id": i, "field": None, "reason": "format_loss", "fixed_ids": []})
        for field in lost:
            transition = _transition(before, after, field, enum_fields)
            matches = []
            if transition is not None:
                for group in groups:
                    if group["field"] != field or group["condition"] != case.condition:
                        continue
                    fixed = [
                        j
                        for j in group["repaired_ids"]
                        if _transition(rows[j], failed.rows[j], field, enum_fields) == transition
                    ]
                    if fixed:
                        matches.append((group, fixed))
            fixed = []
            if len(matches) == 1:
                matched, fixed = matches[0]
                matched["counterexamples"].append(i)
                reason = "same_condition_and_transition"
            elif transition is None:
                reason = "unsupported_transition"
            else:
                reason = "ambiguous" if matches else "no_matching_repair"
            links.append({"id": i, "field": field, "reason": reason, "fixed_ids": fixed})

    # Never turn an already failing critical-field example into a whole-case preserve_id.
    controls = [c for c in cases if rows[c.ident]["passed"] and c.ident not in damaged]
    by_id = {c.ident: c for c in cases}
    for group in groups:
        group["retry"] = bool(group["counterexamples"])
        matched_passes = [i for i in group["counterexamples"] if rows[i]["passed"]]
        example = by_id[group["ids"][0]]
        field = group["field"]
        ordinary = min(
            controls,
            key=lambda c: (
                c.condition != group["condition"],
                c.expected.get(field) == example.expected.get(field),
            ),
            default=None,
        )
        group["contrast"] = (
            matched_passes[0] if matched_passes else (ordinary.ident if ordinary else None)
        )
    groups.sort(key=lambda g: not g["retry"])
    packet["focus"]["priority"] = next((g for g in groups if g["eligible"]), None)
    packet["last_rejection"] = {
        "patch": patch,
        "harm": harm,
        "failed_hash": failed.key,
        "fixed": delta["fixed"],
        "changes": changes,
        "critical_losses": delta["critical_losses"],
        "attribution": links,
    }
    return packet


class RepairEvolution(Evolution):
    """Use the same selection and accounting as Evolution, with scoped retry feedback."""

    def __init__(self, *args, enum_fields=(), explicit_boundary=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.enum_fields = frozenset(enum_fields)
        if not self.enum_fields <= self.cases[0].expected.keys():
            raise ValueError("未声明的枚举字段")
        self.explicit_boundary = explicit_boundary

    def _edit_request(self, slot, parent, rejected):
        if not rejected:
            return super()._edit_request(slot, parent, rejected)
        patch = rejected["patch"]
        region = parent.region.replace(patch["find"], patch["replace"], 1)
        packet = repair_feedback(
            self.task,
            self.cases,
            parent,
            self.cache[region],
            patch,
            attempt=int(slot[-1]),
            enum_fields=self.enum_fields,
        )
        explicit = slot.startswith("B") or (slot.startswith("E") and self.explicit_boundary)
        return BOUNDARY_EDITOR if explicit else EDITOR, packet


def _arm_result(event, original, parent, retained, failure, critical):
    """Credit only the retained output. Keep the attempted delta for audit."""
    delta = compare(parent, retained, critical)
    recovered = [i for i in failure["fixed"] if retained.rows[i]["passed"]]
    accepted = event["reason"] == "accepted"
    # A rollback also restores all old answers. Never credit it as a repair.
    restored = [i for i in failure["regressed"] if accepted and retained.rows[i]["passed"]]
    restored_fields = {
        i: [field for field in fields if field not in retained.rows[i]["wrong"]]
        for i, fields in failure["critical_losses"].items()
        if accepted
    }
    outcome = "rollback"
    if accepted:
        outcome = "late_from_original" if parent.key == original.key else "cumulative"
    return {
        "reason": event["reason"],
        "outcome": outcome,
        "retained": retained.key,
        "correct": retained.correct,
        "retained_delta": delta,
        "kept_fixes": recovered,
        "restored_cases": restored,
        "restored_fields": restored_fields,
        "complete_repair": (
            accepted
            and recovered == failure["fixed"]
            and restored == failure["regressed"]
            and restored_fields == failure["critical_losses"]
        ),
    }


class PairedRepair(RepairEvolution):
    """Fork once at the first harmful improvement in the first two shared attempts."""

    async def run(self):
        if self.started:
            raise RuntimeError("请新建一次独立运行")
        self.started = True
        original = parent = await self._evaluate(self.task.editable)
        arms, trigger, rejected = {}, None, None
        for step, slot in enumerate(("C1", "E2"), 1):
            if parent.correct == len(self.cases):
                break
            parent, rejected = await self._attempt(slot, parent, parent, rejected)
            event = self.history[-1]
            delta = event.get("comparison")
            if not (
                delta and delta["fixed"] and event["reason"] in {"regression", "critical_loss"}
            ):
                continue
            trigger = {"slot": slot, "failed": event["candidate"], "comparison": delta}
            for arm in ("A", "B"):
                # Two fresh proposals from the same P+F. Only the answer cache is shared.
                retained, _ = await self._attempt(f"{arm}{step + 1}", parent, parent, rejected)
                edit = self.history[-1]
                arms[arm] = _arm_result(edit, original, parent, retained, delta, self.task.critical)
                receipts = self.receipts[edit["receipt_start"] :]
                arms[arm]["physical_calls"] = len(receipts)
                arms[arm]["physical_tokens"] = sum(
                    row["input_tokens"] + row["output_tokens"] for row in receipts
                )
                if "candidate" in edit:
                    patch = json.loads(edit["response"])
                    quotes = re.findall(r'“([^”]+)”|"([^"]+)"|「([^」]+)」', patch["prediction"])
                    edit["prediction_check"]["quoted_in_replace"] = any(
                        phrase.strip() and phrase in patch["replace"]
                        for match in quotes
                        for phrase in match
                    )
            break

        return {
            "complete": True,
            "partition": "dev",
            "cases": len(self.cases),
            "status": "paired" if trigger else "not_triggered",
            "original": original.key,
            "parent": parent.key,
            "trigger": trigger,
            "arms": arms,
            "versions": {
                v.key: {"text": v.text, "correct": v.correct, "rows": v.rows}
                for v in self.cache.values()
            },
            "attempts": self.history,
            "receipts": self.receipts,
            "calls": len(self.receipts),
            "tokens": self.tokens,
        }
