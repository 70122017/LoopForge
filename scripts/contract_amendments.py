"""Local data audit for the fictional Tonghe procurement policy. Never a model tool."""

from collections import Counter, defaultdict
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import database_values, freeze_cases
from packages.evaluation.skill_bundle import Bundle, encode, lines, parse

PACK = Path(__file__).resolve().parents[1] / "examples/contract-amendments"
MONEY = ("原合同额", "历史净增额", "本次变更额", "经办权限")
FLAGS = ("基础材料齐全", "补正说明齐全", "应急授权有效")


def decide(data):
    """Cross-check hand-annotated rows from the stated input only, without IDs or labels."""
    if (
        set(data) != {"操作", "事由", *MONEY, *FLAGS}
        or any(type(data[k]) is not int for k in MONEY)
        or any(type(data[k]) is not bool for k in FLAGS)
        or data["操作"] not in ("提交", "补正重提", "撤销")
        or data["事由"] not in ("调价", "换规格", "抢修")
        or data["原合同额"] <= 0
        or data["经办权限"] < 0
    ):
        raise ValueError("采购申请缺少依据或字段格式错误")
    change, limit = data["本次变更额"], data["经办权限"]
    total = change + data["历史净增额"]
    if data["操作"] == "撤销":
        rule, level, basis = "R0", "无", "操作"
    elif not data["基础材料齐全"]:
        rule, level, basis = "R1", "无", "基础材料齐全"
    elif data["操作"] == "补正重提" and not data["补正说明齐全"]:
        rule, level, basis = "R2", "无", "补正说明齐全"
    elif total * 10 > data["原合同额"]:
        rule, level, basis = "R3", "评审会", "拟累计净增额"
    elif data["事由"] == "换规格":
        rule, level, basis = "R4", "采购总监", "事由"
    elif change > 2 * limit:
        rule, level, basis = "R5", "采购总监", "本次变更额"
    elif change <= limit:
        rule, level, basis = "R8", "无", "本次变更额"
    elif data["事由"] == "抢修" and data["应急授权有效"]:
        rule, level, basis = "R6", "无", "应急授权有效"
    else:
        rule, level, basis = "R7", "采购经理", "经办权限"
    conclusion = {"R0": "撤销归档", "R1": "退回补充", "R2": "退回补充"}.get(
        rule, "登记生效" if level == "无" else "待复签"
    )
    return {
        "审核结论": conclusion,
        "是否重新签批": level != "无",
        "审批层级": level,
        "退回补充材料": conclusion == "退回补充",
        "规则编号": rule,
        "依据字段": basis,
        "拟累计净增额": total,
    }


def rehearsal(root):
    """Construct a rehearsal without opening the formal dataset or writing to the source."""
    root.mkdir()
    for name in ("config.yaml", "SKILL.md"):
        copyfile(PACK / name, root / name)
    copyfile(PACK / "rehearsal.jsonl", root / "dataset.jsonl")
    spec = parse((PACK / "iteration.json").read_text())
    spec["families"] = {
        row["family"]: "locked_test"
        if row["family"].startswith("演练材料")
        else spec["families"][row["family"]]
        for row in lines(root / "dataset.jsonl")
    }
    (root / "iteration.json").write_text(encode(spec) + "\n")


def audit(root):
    """Validate once before sealing. Exercise the same split and grading checks as an actual run."""
    if (root / "seal.json").exists():
        raise ValueError("sealed packet")
    bundle = Bundle(root)
    plan = parse((root / "iteration.json").read_text())
    if set(plan["families"]) != {r.family for r in bundle.items.values()}:
        raise ValueError("题族与分区表不一致")
    groups = defaultdict(list)
    assigned = {}
    cases = {}
    seen = set()
    recomputed = {}
    columns = ("规则编号", "审核结论", "审批层级", "依据字段")
    rules = [
        tuple(c.strip() for c in line.strip("|").split("|"))
        for line in bundle.skill.splitlines()
        if line.startswith("| R")
    ]
    if Counter(r[0] for r in rules) != Counter(f"R{i}" for i in range(9)):
        raise ValueError("制度规则表不完整或重复")
    for n, (uid, row) in enumerate(bundle.items.items(), 1):
        key = fingerprint(row.input)
        if key in seen:
            raise ValueError("采购申请重复")
        seen.add(key)
        recomputed[uid] = fingerprint(decide(row.input))
        if recomputed[uid] != fingerprint(row.expected):
            raise ValueError(f"采购申请第 {n} 条与规则复算不符")
        if tuple(row.expected[c] for c in columns) not in rules:
            raise ValueError("申请审核结论与制度规则表不符")
        if not set(plan["critical"]) <= row.expected.keys():
            raise ValueError("未知关键字段")
        groups[row.family].append(row)
        assigned[uid] = plan["families"][row.family]
        q, a = database_values(row)
        cases[uid] = SimpleNamespace(id=n, question=q, expected_answer=a)
    freeze_cases(bundle, cases, assigned)
    for pair in groups.values():
        if len(pair) != 2:
            raise ValueError("缺少对照申请")
        a, b = pair
        if (
            a.prompt != b.prompt
            or sum(a.input[k] != b.input[k] for k in a.input) != 1
            or a.expected["规则编号"] == b.expected["规则编号"]
        ):
            raise ValueError("同一题族应只改变一个条件并产生不同适用规则")
    for trial, contract in bundle.plan("imported").expected():
        if (
            trial.candidate == "B"
            and not bundle.score(trial, contract, bundle.reference(bundle.items[trial.case])).passed
        ):
            raise ValueError("参考答案未通过正式评分")
    rules_seen = sorted({row.expected["规则编号"] for row in bundle.items.values()})
    if set(rules_seen) != {r[0] for r in rules}:
        raise ValueError("未覆盖全部制度规则")
    return {
        "cases": dict(Counter(assigned.values())),
        "contrast_pairs": len(groups),
        "rule_ids": rules_seen,
        "verified_references": len(recomputed),
        "recomputed_sha": fingerprint(recomputed),
        "check_source_sha": fingerprint(Path(__file__).read_text()),
        "manifest": bundle.manifest,
        "plan_sha": fingerprint(plan),
        "grader_sha": bundle.grader_sha,
    }


def seal(root, *, preview=None):
    summary = audit(root)
    if preview is not None:
        if (
            preview["manifest"] != summary["manifest"]
            or preview["partitions"] != summary["cases"]
            or preview["grader_sha"] != summary["grader_sha"]
            or preview["settings_sha"] != summary["plan_sha"]
        ):
            raise ValueError("核验后的任务与预览不一致")
        summary["fixture_preview_sha"] = preview["seal"]
        summary["budget_preview"] = preview["budget_preview"]
    with (root / "seal.json").open("x") as f:
        f.write(encode(summary) + "\n")
    return summary
