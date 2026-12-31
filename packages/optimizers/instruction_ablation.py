"""Controlled history ablation. Keep earlier sealed optimizers unchanged."""

from __future__ import annotations

from copy import copy

from packages.optimizers.instruction_evolution import EDITOR, feedback
from packages.optimizers.instruction_memory import MemoryEvolution

# Both arms receive literally the same system message. Only the record in the
# user payload, not the editor objective or validation policy, can differ.
SHARED_EDITOR = (
    EDITOR.replace(
        "同一错误组中至少两个不同 source 的错题",
        "同一组中至少两个不同 source 的案例，至少一道是当前错题",
    ).replace(
        "有 last_rejection 时，先检查失败条件为什么会误伤正确案例，在当前 parent 上收窄条件。",
        "先判断指令能否修复错误。检查假设、范围、歧义和冲突，优先修正错误旧条件，避免逐题堆例外。",
    )
    + """
current_ids 是当前错误。仅允许引用该组明确列出的 historical_ids 作为第二个来源，
同时将它列入 preserve_ids。历史案例不能单独作为依据。
若有 history，参考本分支历次修改、已修复行为和误伤，检验旧假设。历史成功不能保证规则正确。
只输出约定对象，不能增加字段或 Markdown。"""
)


class AblationEvolution(MemoryEvolution):
    """R starts over, E uses paired evidence, M adds its own repair history."""

    def _edit_request(self, slot, parent, rejected):
        # Neither feedback's retry sorting nor last_rejection may leak the
        # trail to the evidence-only branch. Both receive the same current sheet.
        packet = feedback(self.task, self.cases, parent, int(slot[-1]), None)
        branch = slot[0]
        if branch in ("E", "M"):
            # Isolate the accepted-ancestor walk. The sealed implementation
            # calls its memory path M; never relabel the real events in place.
            view = copy(self)
            view.history = [
                {**e, "slot": "C1" if e["slot"] == "C1" else "M" + e["slot"][1:]}
                for e in self.history
                if e["slot"] == "C1" or e["slot"].startswith(branch)
            ]
            view._with_memory(packet, parent)
            trail = packet.pop("memory")
            for group in packet["groups"]:
                # Keep only pairing, not previous output, diff or parent lineage.
                group.pop("repair", None)
            if branch == "M":
                packet["history"] = trail
        else:
            for group in packet["groups"]:
                group.update(current_ids=group["ids"], historical_ids=[])
        return SHARED_EDITOR, packet
