"""Offline comparison of repaired development fields across archived training paths."""

import argparse
import asyncio
import gzip
import io
import json
import tempfile
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from packages.benchmark import basis_study, rewrite_notes, rewrite_review, rewrite_study
from packages.benchmark.grading_basis import development_basis
from packages.benchmark.materials import digest, load
from packages.benchmark.rewrite_course_merge import CourseReplay, rows_for
from packages.benchmark.skillopt_refund import require, write
from packages.optimizers.skillopt_review import reflection_reason

ROOT = rewrite_notes.ROOT
REPORT = ROOT / "2026-12-27/rewrite-relapse.json"


async def archives(collect):
    for i in range(1, 6):
        patch = i == 5
        folder = basis_study.EVIDENCE if patch else ROOT / f"2026-12-25/rewrite-0{i}"
        with gzip.open(folder / "receipts.json.gz") as stream:
            data = json.load(stream)
        record = {"plan": {"tasks": data["plan"]["tasks"]}, "results": {}}
        for name, g in data["results"].items():
            record["results"][name] = {
                "search": g["search"] if patch else {"rewrite": g["search"]["rewrite"]}
            }
        del data

        def save(name, arm, meter, run, patch=patch, i=i):
            prefix = arm if patch else str(i)
            collect(prefix + name[0], name, meter, run)

        await rewrite_review.replay(
            record,
            trial=basis_study if patch else rewrite_study,
            meter_type=CourseReplay,
            inspect_run=save,
        )


# Manual review of the relevant claims in *accepted* relapse steps only.
# (source receipt, zero-based suggestion indices). No matching by similarity.
REVIEW = {
    "1c2": (
        "mixed",
        [(115, [1]), (118, [2]), (119, [1]), (120, [4]), (121, [1])],
        [1],
        ["具备保留席资格时，可用席位", "保留席资格本身不改变席位计数方式"],
        "失败侧按资格算席，成功侧称资格不影响计数。最终在同一建议并列矛盾条件，正文两句都写入。处理变化牵连占席和催缴。",
    ),
    "1p2": (
        "choice",
        [(114, [0]), (115, [2]), (116, [3]), (118, [0]), (119, [4]), (120, [0, 2])],
        [0, 2],
        ["复核：仅当最终存在未修复缺陷", "不合格量 = 缺页数", "第三步，加回"],
        "成功侧允许补印触发复核，失败侧内部已有两种说法。合并选择只看净缺陷，漏掉 D22 多印。两种说法都不完整。D16 合格量另计，正文保留正确公式。",
    ),
    "1p6": (
        "no_target",
        [(368, [0]), (370, [0]), (372, [0]), (373, [0]), (374, [0])],
        [],
        ["不合格量 = 缺页数", "第三步，加回"],
        "合格量建议未入选，只选优先和复核。原有并集与加回规则仍在，D12 合格输出复发，不能判重写违反选中建议。",
    ),
    "4c3": (
        "inherited",
        [(163, [0]), (164, [3]), (165, [3]), (167, [4]), (168, [0])],
        [0],
        ["因具备保留席资格而被录取并占席"],
        "失败侧已有因资格录取即占用的歧义。成功侧区分资格与占用，未给出普通余席判据。最终沿用失败侧解释，正文照写。",
    ),
    "4c5": (
        "underspecified",
        [(245, [0]), (246, [2]), (247, [2]), (248, [1]), (249, [4]), (250, [0])],
        [0],
        ["仅具备保留席资格但未实际占用", "实际占用保留席时"],
        "删除凭资格认定占用，没给出普通席耗尽时如何判定。正文按建议删除。反向漏判不能算重写偏离。",
    ),
    "4c6": (
        "mixed",
        [(318, [0]), (319, [2]), (320, [1]), (322, [2]), (323, [4])],
        [4],
        ["具备保留席资格者录取占席", "视为实际占用保留席"],
        "成功侧区分资格与占用，最终向这条成功建议加入资格者录取即实际占用。选中后正文与附录都写入。",
    ),
    "4p2": (
        "rule_present",
        [(90, [0, 2]), (91, [1]), (92, [0, 1]), (93, [0, 1]), (94, [0, 1])],
        [0, 1],
        ["不合格数 = 缺页数", "合格件数 = max", "动作=停止、等签或交付时，补印量一律"],
        "合格公式、等签补印归零及按缺口取整均保留。D12 等签仍补印，D23 合格少算一件、补印跟着变。",
    ),
}


def review(key, e, run, m, rows):
    from skillopt.utils import extract_json

    label, index, targets, fragments, reason = REVIEW[key]
    pool = e["merged_suggestions"]
    chosen = e["ranking"]["selected_indices"]
    require([pool[i] for i in chosen] == e["selected_suggestions"], "selection drift")
    require(set(targets) <= set(chosen), "missing selected proposal")
    packet = []
    for num, indices in index:
        row = run["receipts"][num - 1]
        require(row["n"] == num and row["step"] == e["round"], "wrong receipt")
        data = extract_json(row["content"])
        items = data.get("patch", data)["revise_suggestions"]
        packet.append(
            {
                "no": num,
                "side": m.analysts[num][0] if num in m.analysts else "merge",
                "instructions": {str(i): items[i]["instruction"] for i in indices},
            }
        )
    require(items == pool, "final merge drift")
    text = run["versions"][str(e["candidate_id"])]
    require(all(f in text for f in fragments), "recheck candidate")
    return {
        "merge_review": label,
        "observation": reason,
        "proposals": packet,
        "selected_indices": chosen,
        "relevant_selected": targets,
        "rewrite": rows[-1]["n"],
        "candidate_lines": [
            line for line in text.splitlines() if any(f in line for f in fragments)
        ],
    }


def feedback(name, task, run, m, e):
    from skillopt.gradient.reflect import fmt_minibatch_trajectories

    from packages.benchmark.basis_minibatch import snapshot

    batch, rows = rows_for(run, e)
    facts = {f"D{int(f['task_id']) + 1:02}": f for f in batch["failures"]}
    opt = [x for x in run["receipts"] if x["role"] == "optimizer" and x["step"] == e["round"]]
    groups = {x["n"]: m.analysts[x["n"]] for x in opt if x["n"] in m.analysts}
    order = [case for _, ids in groups.values() for case in ids]
    basis = development_basis(name, task["cases"])
    details = {}
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d)
        items = snapshot(folder, task["cases"], rows, batch, order)
        items_by_case = dict(zip(order, items, strict=True))
        for receipt, (side, ids) in groups.items():
            require(all((i in facts) == (side == "failure") for i in ids), "split drift")
            chunk = [items_by_case[i] for i in ids]
            original = fmt_minibatch_trajectories(chunk, str(folder / "predictions"))
            # Pre-native adapters appended control examples to the trajectory.
            # Verify the original separately, then audit controls in the unmodified input.
            user = m.inputs[receipt][1]
            cleaned = "\n".join(
                l for l in user.splitlines() if not l.startswith("Development pair ")
            )
            require(original in cleaned, f"trajectory drift {receipt}")
            if side == "failure":
                require(("判分依据：" in original) == (m.arm == "basis"), "unexpected basis mode")
            if side == "success":
                continue
            for i, item in zip(ids, chunk, strict=True):
                fact = dict(facts[i])
                item["fail_reason"] = reflection_reason(
                    fact, SimpleNamespace(**task["cases"][i]), basis
                )
                details[i] = fact["grading_basis"]
            preview = fmt_minibatch_trajectories(chunk, str(folder / "predictions"))
            require(preview.count("判分依据：") == len(ids), "basis omitted")
    require(set(facts) == set(details), "failure coverage")
    downstream = [x["n"] for x in opt if x["n"] not in groups]
    visible = [
        i
        for i in downstream
        if any(
            v["question"] in m.inputs[i][1]
            for v in task["cases"].values()
            if v["partition"] == "train"
        )
    ]
    return opt, groups, details, visible


def analyze(key, name, m, run):
    patch = key[0] not in "1234"
    batches, answers = rewrite_notes.training(m.p, run)
    attempts = run["trace"]["attempts"]

    def working(e):
        return batches[tuple(e["development_execution_ids"])]

    prev = set(working(attempts[0])["wrong"])
    original = prev.copy()
    seen = prev.copy()
    exposed = set()
    history = []
    events = []
    accepted = 0
    last = None
    answers_by_case = {
        x["n"]: json.loads(x["content"])
        for x in run["receipts"]
        if x["role"] == "target" and x["phase"] == "train"
    }

    def response(batch, case):
        start, end = batch["receipts"]
        (row,) = [x for x in run["receipts"][start - 1 : end] if x["case"] == case]
        return {"receipt": row["n"], "value": answers_by_case[row["n"]]}

    for e in attempts:
        n = e["round"]
        require(e["parent_candidate_id"] == last, "parent drift")
        opt, groups, details, visible = feedback(name, m.p, run, m, e)
        src = {i: (num, side) for num, (side, ids) in groups.items() for i in ids}
        step = {
            "step": n,
            "decision": e["decision"],
            "failures": len(details),
            "downstream_with_question": visible,
            "analysts": {str(i): ids for i, (_, ids) in groups.items()},
        }
        history.append(step)
        if e.get("upstream_action") != "accept_new_best":
            continue
        accepted += 1
        last = e["candidate_id"]
        sha = digest(run["versions"][str(last)])
        (cand,) = [v for v in batches.values() if v["candidate"] == last and v["sha"] == sha]
        new = set(cand["wrong"])
        exposed.update(seen - prev)
        back = (new - prev) & seen
        step.update(
            lost=sorted(new - prev),
            fixed=sorted(prev - new),
            relapsed=sorted(back),
            wrong=sorted(new),
        )
        if back:
            if not patch:
                step["review"] = review(key + str(n), e, run, m, opt)
                step["isolated_failure_basis"] = details
            for f in sorted(back):
                case, field = f.split("/")
                receipt, side = src[case]
                case_data = m.p["cases"][case]
                require(case_data["partition"] == "train", "not development")
                basis = development_basis(name, m.p["cases"])
                controls = []
                for num, (s, _) in groups.items():
                    if s != "failure" or case_data["question"] not in m.inputs[num][1]:
                        continue
                    if side == "success":
                        pairs = [
                            json.loads(l.removeprefix("Development pair "))
                            for l in m.inputs[num][1].splitlines()
                            if l.startswith("Development pair ")
                        ]
                        require(
                            any(
                                p["compare"]["question"] == case_data["question"]
                                and json.loads(p["compare"]["reference"]) == answers[case]
                                for p in pairs
                            ),
                            "control not verified",
                        )
                    controls.append(num)
                events.append(
                    {
                        "step": n,
                        "key": f,
                        "working_already_wrong": f in working(e)["wrong"],
                        "source": side,
                        "analyst": receipt,
                        "same_case_reason": details.get(case),
                        "isolated_field_explanation": basis(
                            case_data["question"], case_data["expected_answer"], [field]
                        ),
                        "visible_to_failure": controls,
                        "working": response(working(e), case),
                        "candidate": response(cand, case),
                        "other_failure_fields": [
                            x.split("/")[1]
                            for x in working(e)["wrong"]
                            if x.startswith(case + "/") and x != f
                        ],
                        "expected": answers[case][field],
                        "candidate_receipts": cand["receipts"],
                    }
                )
        prev = new
        seen.update(new)
    require(last == run["retained"], "retained drift")
    for event in events:
        event["first_recovery"] = next(
            (
                s["step"]
                for s in history
                if s["step"] > event["step"] and "wrong" in s and event["key"] not in s["wrong"]
            ),
            None,
        )
        event["still_wrong"] = event["key"] in prev
    summary = {
        "steps": len(history),
        "accepted": accepted,
        "follow_steps": accepted - 1,
        "relapse_steps": sum(bool(s.get("relapsed")) for s in history),
        "observable": len(exposed),
        "relapsed": len({x["key"] for x in events}),
        "events": len(events),
        "success_side": sum(x["source"] == "success" for x in events),
        "success_only": sum(not x["visible_to_failure"] for x in events),
        "downstream_questions": sum(bool(s["downstream_with_question"]) for s in history),
        "same_case_other_fields": sum(
            x["source"] == "failure" and not x["working_already_wrong"] for x in events
        ),
        "working_wrong": sum(x["working_already_wrong"] for x in events),
        "unrecovered": sum(x["first_recovery"] is None for x in events),
        "last_wrong": len(prev & {x["key"] for x in events}),
        "original_fixed": len(original - prev),
        "new_losses": len(prev - original),
        "failure_previews": sum(s["failures"] for s in history),
        "requests": len(m.rows),
    }
    return {
        "summary": summary,
        "repair_with_followup": sorted(exposed),
        "events": events,
        "history": history,
    }


async def diagnose():
    paths = {}

    def collect(key, name, m, run):
        paths[key] = analyze(key, name, m, run)

    await archives(collect)
    totals = {}
    for tag, keys in (("course", ["1c", "2c", "3c", "4c"]), ("print", ["1p", "2p", "3p", "4p"])):
        sums = Counter()
        for k in keys:
            sums.update(paths[k]["summary"])
        totals[tag] = dict(sums)
    require(
        {k + str(s["step"]) for k, p in paths.items() for s in p["history"] if "review" in s}
        == set(REVIEW),
        "missing review",
    )
    paired = {}
    for name in ("c", "p"):
        arms = ("plain" + name, "basis" + name)
        common = set.intersection(*(set(paths[k]["repair_with_followup"]) for k in arms))
        paired[name] = {
            "common_fields": sorted(common),
            "relapses": {k: sorted(common & {x["key"] for x in paths[k]["events"]}) for k in arms},
        }
    return {
        "patch_common": paired,
        "scope": "Accepted development lineage only. Original working batch is step zero. Labels cover only Rewrite relapse steps. Isolated reasons are previews, never new responses.",
        "rewrite_totals": totals,
        "paths": paths,
    }


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--export", action="store_true")
    export = args.parse_args().export
    with redirect_stdout(io.StringIO()):
        report = asyncio.run(diagnose())
    if export:
        write(REPORT, report)
    require(report == load(REPORT), "report drift")
    print(report["rewrite_totals"])


if __name__ == "__main__":
    main()
