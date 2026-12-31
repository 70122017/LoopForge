"""Read-only G05a venue diagnosis. The hand-specified hypotheses are not model answers."""

from __future__ import annotations

import json
import re

from packages.benchmark import g05_paired, g05_transfer
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import Version, feedback, grade
from packages.optimizers.instruction_rules import (
    Observation,
    Proposals,
    Vocabulary,
    observations,
    screen,
)

ARCHIVE = g05_transfer.ARCHIVE.parent.parent / "g05a-transfer.json"
ARCHIVE_HASH = "eebfe1998a612b2b1b996d724f7c570a66fbd95cecbecdc47e65067f0bdd495d"


def visible_facts(question):
    """Manual vocabulary for the 12 published developer inputs, not a production parser."""
    facts = {}
    for field, mapping in (
        (
            "事项",
            {
                "运输": "进场|进馆|运入|运进馆",
                "其他": "证件|施工证|通行证|入场证|申请办证|现场电子指示板|冷柜",
            },
        ),
        ("时段", {"白天": "现工单确认改为白天", "夜间": "夜间|晚上|夜班|夜里|今晚"}),
        ("尺寸", {"大型": "大型", "小件": "小幅|可手提"}),
    ):
        for value, pattern in mapping.items():
            if hit := re.search(pattern, question):
                facts[field] = Observation(value=value, quote=hit[0])
                break
    return facts


def dev_projection(archive):
    task, cases = g05_paired.material("venue")
    answers = {r["id"]: r for r in archive["answers"]}
    rows = {c.ident: grade(canonical(answers[c.ident]["P0"]), c.expected) for c in cases}
    parent = Version(task.editable, task.render(task.editable), rows)
    packet = feedback(task, cases, parent, 1, None)
    space = Vocabulary(
        facts={"事项": ("运输", "其他"), "尺寸": ("大型", "小件"), "时段": ("夜间", "白天")},
        actions={"route": task.allowed_literals},
    )
    packet["vocabulary"] = space.model_dump(mode="json")
    for c in packet["cases"]:
        c["facts"] = observations(space, c["question"], visible_facts)
    group = next(g for g in packet["groups"] if g["condition"] == "展品进场")
    hypotheses = Proposals.model_validate(
        {
            "rules": [
                {
                    "field": "route",
                    "from": "desk",
                    "to": "dispatch",
                    "otherwise": "keep_parent",
                    "all_of": {"事项": "运输", **facts},
                    "evidence_ids": group["ids"],
                    "preserve_ids": [r["id"] for r in packet["cases"] if r["passed"]],
                }
                for facts in ({"时段": "夜间"}, {"尺寸": "大型"}, {"时段": "夜间", "尺寸": "大型"})
            ]
        }
    )
    return {
        "source": "manual_hypotheses_on_archived_dev_only",
        "facts": {c["id"]: c["facts"] for c in packet["cases"]},
        **screen(hypotheses, packet),
    }


def audit():
    data = load(ARCHIVE)
    if digest(data) != ARCHIVE_HASH:
        raise ValueError("工单复测存档已改变")
    texts, cases = g05_transfer.materials()
    original = load(g05_transfer.ARCHIVE)["examples"]["venue"]
    projections = dev_projection(original)
    answers = {a: {r["id"]: canonical(r["actual"][a]) for r in data["answers"]} for a in texts}
    scores = g05_transfer.score(cases, answers)
    if any(data["summary"][k] != v for k, v in scores.items()):
        raise ValueError("逐题重算与存档汇总不符")
    changes = scores["paired_new_only"]
    records = {}
    for arm in ("A2", "B2"):
        text = texts[arm]
        patch = next(e["patch"] for e in original["edits"] if e["slot"] == arm)
        msg = patch["prediction"]
        records[arm] = {
            "claim_repair_first": "设备故障规则先于展品进场规则" in msg,
            "prediction": msg,
            "entry_clause_before_repair": text.index("展品进场中") < text.index("现场设备故障"),
            "ambiguous_clause": "夜间进场且需吊装或运入大型展品" in text,
            "regressions": [
                {
                    "id": i,
                    "question": cases[i][1],
                    "expected": cases[i][2],
                    "actual": json.loads(answers[arm][i]),
                }
                for i in changes[f"{arm}_vs_P0"]["regressed"]
            ],
        }
    return {
        "source": "archived_deepseek_regrade_and_manual_projection",
        "external_requests": 0,
        "new_model_answers": 0,
        "archive": ARCHIVE_HASH,
        "paired_new_only": changes,
        "observed": records,
        "development": projections,
    }


if __name__ == "__main__":
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
