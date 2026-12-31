"""Opt-in five-way trial. Only the memory branch may reuse verified ancestral fixes."""

from __future__ import annotations

from packages.optimizers.instruction_evolution import Evolution, _diff, compare, feedback
from packages.optimizers.instruction_repair import BOUNDARY_EDITOR
from packages.optimizers.instruction_rules import observations

MEMORY_EDITOR = (
    BOUNDARY_EDITOR.replace(
        "同一错误组中至少两个不同 source 的错题",
        "同一组中至少两个不同 source 的案例，其中至少一道是当前错题",
    )
    + """
memory 只包含本路线过去的尝试。根据真实修复和误伤检验条件，不要复用失败改法。
current_ids 是当前错题。historical_ids 只含曾经同组答错、经保留版本修好且现在仍正确的案例。
只有组内提供 historical_ids 时，才可把它与当前错题一起写入 evidence_ids，
并在 preserve_ids 中保留它。历史案例不能单独构成修改依据，也不计入新增修复数。"""
)


class MemoryEvolution(Evolution):
    """Share the first proposal. Fork independent, ordinary and memory-assisted continuations."""

    def __init__(self, *args, vocabulary=None, extract=None, **kwargs):
        super().__init__(*args, **kwargs)
        if (vocabulary is None) != (extract is None):
            raise ValueError("词表与事实提取器需配套提供")
        self.vocabulary = vocabulary
        if vocabulary is not None:
            self.facts = {
                c.ident: observations(vocabulary, c.question, extract) for c in self.cases
            }

    def _with_memory(self, packet, parent):
        versions = {v.key: v for v in self.cache.values()}
        trail = []
        links = []
        cursor = self.cache[self.task.editable]
        for event in self.history:
            if event["slot"] != "C1" and not event["slot"].startswith("M"):
                continue
            if event["parent"] != cursor.key:
                raise ValueError("经验记录与当前分支不一致")
            note = {"attempt": event["slot"], "result": event["reason"]}
            if "candidate" in event:
                child = versions[event["candidate"]]
                delta = compare(cursor, child, self.task.critical)
                note.update(
                    change=event["diff"],
                    fixed=delta["fixed"],
                    regressed=delta["regressed"],
                    critical_losses=delta["critical_losses"],
                )
                if event["reason"] == "accepted":
                    if delta["reason"] != "accepted" or event["retained"] != child.key:
                        raise ValueError("未验证的历史修复")
                    groups = feedback(self.task, self.cases, cursor, 1, None)["groups"]
                    links.append((cursor, child, groups, delta["fixed"]))
                    cursor = child
            trail.append(note)
        if cursor.key != parent.key:
            raise ValueError("只能从本分支保留的父版继续")
        packet["memory"] = trail
        cases = {c.ident: c for c in self.cases}
        for group in packet["groups"]:
            current = group["ids"]
            group.update(current_ids=current, historical_ids=[])
            field = group["field"]
            if group["eligible"] or not field:
                continue
            # Never combine two historical cases to qualify a change. Require a live error
            # that already co-occurred with this witness, in the same direction and group.
            for before, after, old_groups, fixed in reversed(links):
                match = next(
                    (
                        g
                        for g in old_groups
                        if all(g[k] == group[k] for k in ("field", "condition", "direction"))
                        and set(current) <= set(g["ids"])
                    ),
                    None,
                )
                if not match:
                    continue
                witness = next(
                    (
                        i
                        for i in match["ids"]
                        if i in fixed
                        and parent.rows[i]["passed"]
                        and not cases[i].rule_quote
                        and not before.rows[i]["format_error"]
                        and before.rows[i]["wrong"] == [field]
                        and all(
                            cases[i].family != cases[j].family
                            and type(cases[i].expected[field]) is type(cases[j].expected[field])
                            and cases[i].expected[field] == cases[j].expected[field]
                            and parent.rows[j]["wrong"] == [field]
                            and not parent.rows[j]["format_error"]
                            for j in current
                        )
                    ),
                    None,
                )
                if witness is not None:
                    group.update(
                        historical_ids=[witness],
                        ids=[*current, witness],
                        eligible=True,
                        supporting_families=group["families"] + 1,
                        repair={
                            "from": before.key,
                            "to": after.key,
                            "prior_output": before.rows[witness]["actual"],
                        },
                    )
                    break
        packet["focus"]["priority"] = next((g for g in packet["groups"] if g["eligible"]), None)

    def _edit_request(self, slot, parent, rejected):
        packet = feedback(self.task, self.cases, parent, int(slot[-1]), rejected)
        if self.vocabulary is not None:
            packet["vocabulary"] = self.vocabulary.model_dump(mode="json")
            for case in packet["cases"]:
                case["facts"] = self.facts[case["id"]]
        if slot.startswith("M"):
            self._with_memory(packet, parent)
            return MEMORY_EDITOR, packet
        return BOUNDARY_EDITOR, packet

    async def run(self):
        if self.started:
            raise RuntimeError("请新建一次独立运行")
        self.started = True
        original = await self._evaluate(self.task.editable)
        n = len(self.cases)
        first, failure = original, None
        if original.correct < n:
            first, failure = await self._attempt("C1", original, original)
        best = dict.fromkeys(("R", "E", "M"), first)
        failures = {"R": None, "E": failure, "M": failure}
        for step in (2, 3):
            for branch in best:
                if best[branch].correct == n:
                    continue
                parent = original if branch == "R" else best[branch]
                best[branch], failures[branch] = await self._attempt(
                    f"{branch}{step}", parent, best[branch], failures[branch]
                )
        versions = {"P0": original, "E1": first, **{b + "3": v for b, v in best.items()}}
        return {
            "versions": {
                label: {
                    "hash": v.key,
                    "text": v.text,
                    "correct": v.correct,
                    "diff": _diff(original.text, v.text),
                }
                for label, v in versions.items()
            },
            "comparisons": {
                "M3-" + k: compare(v, best["M"], self.task.critical)
                for k, v in versions.items()
                if k != "M3"
            },
            "attempts": self.history,
            "results": {v.key: v.rows for v in self.cache.values()},
            "calls": len(self.receipts),
            "tokens": self.tokens,
        }
