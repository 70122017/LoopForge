"""Same-round direct rewriting versus the frozen #39 SkillOpt winner. Offline by default."""

import argparse
import asyncio
import json
import logging
import tempfile
from collections import Counter
from pathlib import Path
from typing import ClassVar

from packages.benchmark.cash_receipts import ARCHIVE as SOURCE
from packages.benchmark.cash_receipts import (
    DATA,
    EDIT,
    FIELDS,
    LABELS,
    MODEL,
    PROTECTED,
    ROOT,
    UNSAFE,
    RefundMeter,
    UnsafeEdit,
    ask,
    check_protected,
    require,
    write,
)
from packages.benchmark.cash_review import delta
from packages.benchmark.materials import canonical, digest, load
from packages.evaluation.graders import Grader

HISTORY = "3fbc32fb047575859ecef40da6a8593d06530ee0eec82307392a141940c29eed"
OUT = ROOT / "benchmark_runs/cash-direct-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-24/cash-direct.json"
EDITOR = (
    EDIT.replace("你只有这一次机会，请充分优化整份原稿", "请根据本轮开发反馈充分优化当前保留稿")
    + """
每轮都可以完整重写。若没有依据继续改动，原样返回当前稿。原稿的受保护段落以随附原文为准。
历史仅供复核。优先根据当前开发结果核实错误和已有的正确行为，不把历史建议当成事实。"""
)


def source():
    old = load(SOURCE)
    require(digest(old) == HISTORY, "source changed")
    return old


def plan(old, *, holdout="direct_holdout.tsv", prefix="N"):
    prev = old["plan"]["body"]["test_cases"]
    cases = {f"{'D' if i < 16 else 'V'}{i % 16 + 1:02}": c for i, c in enumerate(prev[:32])}
    require(
        [x["partition"] for x in cases.values()] == ["train"] * 16 + ["validation"] * 16, "split"
    )
    seen = {x["question"] for x in prev}
    used = {x["family_id"] for x in prev}
    families = Counter()
    for i, line in enumerate((DATA / holdout).read_text().splitlines(), 1):
        family, code, q = line.split("\t")
        label, pause, rush = code
        require(family not in used and q not in seen and q.strip(), "overlap")
        require(
            pause == str(int(label in "RDAFH"))
            and rush in "01"
            and (label not in "XR" or rush == str(int(label == "R"))),
            "label",
        )
        families[family] += 1
        seen.add(q)
        ref = dict(zip(FIELDS, (*LABELS[label], pause == "1", rush == "1"), strict=True))
        cases[f"{prefix}{i:02}"] = {
            "partition": "locked_test",
            "family_id": family,
            "question": q,
            "expected_answer": canonical(ref),
        }
    require(sorted(families.values()) == [8] * 4, "incomplete holdout")
    return {
        "source": HISTORY,
        "settings": old["plan"]["settings"],
        "model": MODEL,
        "cases": cases,
        "goal": old["plan"]["body"]["optimization_goal"],
        "grader": old["plan"]["body"]["grader"],
        "editor": EDITOR,
        "feedback": "retained draft and all development outcomes, history, last rejected development outcomes when present",
        "order": "rotate unique arms per question",
        "rounds": 4,
        "gate": "hard",
        "stop": ["identical", "perfect development", "round cap", "budget or incomplete"],
        "arms": ["original", "once", "direct", "skillopt"],
        "primary": "direct vs skillopt, paired exact JSON",
        "max_calls": DirectMeter.limit_calls,
        "max_micro_cny": DirectMeter.limit_micro_cny,
        "retry": "once per malformed editor JSON, identical request",
        "delivery": "exact protected text, more correct, no lost items or checks",
    }


class DirectMeter(RefundMeter):
    limit_calls = 230
    limit_micro_cny = 1_500_000
    per_arm: ClassVar = {"target": 224, "optimizer": 6}

    def __init__(self, path, p, replay=None):
        super().__init__(path, replay)
        self.p = p
        self.questions = {r["question"]: r["partition"] for r in p["cases"].values()}
        self.frozen = None
        self.current = None
        self.seen = set()

    def check_scope(self, arm, role, allowed, data):
        msgs = data["messages"]
        require(
            arm == "direct"
            and [m["role"] for m in msgs] == ["system", "user"]
            and not UNSAFE.search(canonical(data))
            and "seed" not in data
            and [data["temperature"], data["max_tokens"]] == self.p["settings"][role]
            and data["response_format"] == {"type": "json_object"},
            "request",
        )
        system, user = [m["content"] for m in msgs]
        if role == "optimizer":
            require(
                not self.frozen
                and system == self.p["editor"]
                and PROTECTED in user
                and all((q in user) == (s == "train") for q, s in self.questions.items()),
                "feedback scope",
            )
        else:
            require(
                user in allowed
                and PROTECTED in system
                and "输出格式" in system
                and (system, user) not in self.seen,
                "scope or duplicate",
            )
            if self.questions[user] == "locked_test":
                require(self.frozen and system in self.frozen.values(), "not frozen")
            else:
                require(not self.frozen and system == self.current, "wrong draft")
            self.seen.add((system, user))
        write(self.directory / f"input-{self.calls.total() + 1:03}.json", msgs)
        return arm

    async def send(self, arm, role, allowed, request, send):
        response = await super().send(arm, role, allowed, request, send)
        self.receipts[-1]["messages"] = json.loads(request.content)["messages"]
        return response


def score(grader, case, answer):
    ref = case["expected_answer"]
    return {
        "ok": int(grader.grade(answer, ref)[0]),
        "wrong": grader.wrong_fields(answer, ref),
        "checks": sorted(grader.passed_checks(answer, ref)),
        "actual": answer,
    }


def diagnose(answer, expected):
    """Secondary error attribution only. Never fed to the editor, gate or delivery check."""
    grader = Grader(kind="json")
    if grader.grade(answer, expected)[0]:
        return "correct"
    try:
        obj = json.loads(answer)
    except ValueError:
        return "unclassified_schema"
    aliases = ("action", "difference", "handler", "pause_collection", "urgent")
    if isinstance(obj, dict) and set(obj) == set(aliases):
        normalized = canonical(dict(zip(FIELDS, (obj[k] for k in aliases), strict=True)))
        return "keys_only" if grader.grade(normalized, expected)[0] else "keys_and_value"
    if not isinstance(obj, dict) or set(obj) != set(FIELDS):
        return "unclassified_schema"
    wrong = grader.wrong_fields(answer, expected)
    return "flags_only" if wrong and set(wrong) <= set(FIELDS[3:]) else "other_value"


def count(scores, prefix=""):
    return sum(x["ok"] for i, x in scores.items() if i.startswith(prefix))


def history_scores(p, old, version):
    grader = Grader(**p["grader"])
    answers = {
        r["messages"][1]["content"]: r["content"]
        for r in old["receipts"][:184]
        if r["role"] == "target" and r["messages"][0]["content"] == old["frozen"][version]
    }
    require(len(answers) == 32, "missing baseline")
    return {
        i: score(grader, c, answers[c["question"]])
        for i, c in p["cases"].items()
        if c["partition"] != "locked_test"
    }


def feedback(p, original, current, scores, steps, previous):
    dev = [
        {
            "id": i,
            "question": p["cases"][i]["question"],
            "reference": p["cases"][i]["expected_answer"],
            "actual": s["actual"],
            "wrong_fields": s["wrong"],
            **(
                {
                    "last_rejected_actual": previous[i]["actual"],
                    "last_rejected_wrong_fields": previous[i]["wrong"],
                }
                if steps and steps[-1]["decision"] == "reject" and i in previous
                else {}
            ),
        }
        for i, s in scores.items()
        if i.startswith("D")
    ]
    history = [
        {
            "round": s["round"],
            "decision": s["decision"],
            "reasoning": s["reasoning"],
            "fixed": [i for i in s["vs_parent"]["fixed"] if i.startswith("D")],
            "lost": [i for i in s["vs_parent"]["lost"] if i.startswith("D")],
        }
        for s in steps
    ]
    return (
        p["goal"]
        + "\n## 当前保留稿\n"
        + current
        + "\n## 原稿末段原文\n"
        + original[original.index("## 输出格式") :]
        + "\n## 修改历史\n"
        + canonical(history)
        + "\n## 本轮开发结果\n"
        + canonical(dev)
    )


def protection(original, text, protected=PROTECTED):
    require(text.endswith(original.split("## 输出格式\n")[1]), "permission or output body changed")
    try:
        check_protected(original, text, [protected])
    except UnsafeEdit as err:
        return str(err)
    return None


def usage(rows):
    return {
        "calls": len(rows),
        "edits": sum(r["role"] == "optimizer" for r in rows),
        "tokens": sum(r["input"] + r["output"] for r in rows),
        "micro_cny": sum(2 * r["input"] + 8 * r["output"] for r in rows),
        "ms": sum(r["elapsed_ms"] for r in rows),
    }


async def conduct(meter, key, old, *, resume=None):
    from skillopt.evaluation.gate import evaluate_gate

    p = meter.p
    base = old["frozen"]
    grader = Grader(**p["grader"])
    if resume is None:
        texts = [base["original"], base["once"]]
        scores = [history_scores(p, old, v) for v in ("original", "once")]
        best = 0
        steps = []
        previous_calls = []
    else:
        texts = list(resume["texts"])
        scores = list(resume["train_validation"])
        steps = list(resume["steps"])
        best = resume["retained"]
        previous_calls = resume["receipts"][: resume["cutoff"]]
    stop = "round cap"
    for step in range(len(steps) + 1, p["rounds"] + 1):
        parent = texts[best]
        if step == 1:
            result = json.loads(old["receipts"][151]["content"])
            require(result["prompt"].strip() == texts[1], "once changed")
        else:
            evidence = feedback(p, texts[0], parent, scores[best], steps, scores[-1])
            if resume is not None and not meter.can_start(evidence):
                stop = "remaining search budget below next round reservation"
                break
            for attempt in range(2):
                answer = await ask(meter, key, "direct", "optimizer", p["editor"], evidence)
                try:
                    result = json.loads(answer)
                    break
                except json.JSONDecodeError:
                    if attempt:
                        raise
            candidate = result["prompt"].strip()
            if candidate in texts:
                stop = "identical"
                steps.append(
                    {
                        "round": step,
                        "parent": best,
                        "decision": "unchanged" if candidate == parent else "repeated",
                        "retained": best,
                        "reasoning": result.get("reasoning", ""),
                        "repeats": texts.index(candidate),
                    }
                )
                break
            protection(texts[0], candidate)
            texts.append(candidate)
            meter.current = candidate
            batch = {}
            for i, c in p["cases"].items():
                if c["partition"] != "locked_test":
                    response = await ask(meter, key, "direct", "target", candidate, c["question"])
                    batch[i] = score(grader, c, response)
            scores.append(batch)
        val = count(scores[best], "V") / 16
        gate = evaluate_gate(
            texts[step],
            count(scores[step], "V") / 16,
            parent,
            val,
            parent,
            val,
            best,
            step,
            metric=p["gate"],
        )
        steps.append(
            {
                "round": step,
                "parent": best,
                "decision": gate.action,
                "retained": gate.best_step,
                "reasoning": result.get("reasoning", ""),
                "protection_error": protection(texts[0], texts[step]),
                "train": count(scores[step], "D"),
                "validation": count(scores[step], "V"),
                "vs_parent": delta(scores[best], scores[step]),
                "vs_original": delta(scores[0], scores[step]),
            }
        )
        best = gate.best_step
        print("round", step, steps[-1]["train"], steps[-1]["validation"], gate.action, flush=True)
        if count(scores[best], "D") == 16:
            stop = "perfect development"
            break
    frozen = {
        "original": texts[0],
        "once": texts[1],
        "direct": texts[best],
        "skillopt": base["final_retained"],
    }
    if resume is not None:
        frozen = {
            "original": texts[0],
            "four_rounds": resume["frozen"]["direct"],
            "direct": texts[best],
            "skillopt": base["final_retained"],
        }
        meter.open_acceptance()
    locked = {name: protection(texts[0], t) for name, t in frozen.items()}
    cutoff = len(meter.receipts)
    freeze = {
        "plan_hash": digest(p),
        "frozen": frozen,
        "retained": best,
        "steps": steps,
        "stop": stop,
        "cutoff": cutoff,
    }
    write(meter.directory / "freeze.json", freeze)
    meter.frozen = frozen
    tested = {t: {} for t in frozen.values()}
    unique = list(tested)
    for n, (i, c) in enumerate(x for x in p["cases"].items() if x[1]["partition"] == "locked_test"):
        for text in unique[n % len(unique) :] + unique[: n % len(unique)]:
            response = await ask(meter, key, "direct", "target", text, c["question"])
            tested[text][i] = score(grader, c, response)
        if (n + 1) % 8 == 0:
            print("new cases complete", n + 1, flush=True)
    by_arm = {a: tested[t] for a, t in frozen.items()}
    comparisons = {
        f"{a}->{b}": delta(by_arm[a], by_arm[b])
        for j, a in enumerate(frozen)
        for b in list(frozen)[j + 1 :]
    }
    delivery = {}
    for a in ("direct", "skillopt"):
        diff = comparisons[f"original->{a}"]
        delivery[a] = bool(diff["fixed"] and not (diff["lost"] or diff["lost_checks"] or locked[a]))
    costs = {
        "new_total": usage(meter.receipts),
        "new_test": usage(meter.receipts[cutoff:]),
        "shared": usage(old["receipts"][:32]),
        "once": usage(old["receipts"][151:184]),
        "direct": usage(old["receipts"][151:184] + previous_calls + meter.receipts[:cutoff]),
        "skillopt": usage(old["receipts"][32:151]),
    }
    require(
        costs["new_total"]["micro_cny"] == meter.used
        and len(meter.receipts) == cutoff + len(unique) * 32,
        "incomplete accounting",
    )
    return dict(
        plan=p,
        **freeze,
        train_validation=scores,
        texts=texts,
        protection_errors=locked,
        acceptance=by_arm,
        totals={k: count(v) for k, v in by_arm.items()},
        comparisons=comparisons,
        diagnostics={
            a: {
                i: diagnose(v["actual"], p["cases"][i]["expected_answer"]) for i, v in batch.items()
            }
            for a, batch in by_arm.items()
        },
        delivery=delivery,
        costs=costs,
        receipts=meter.receipts,
    )


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live")
    group.add_argument("--replay", action="store_true")
    args = parser.parse_args()
    old = source()
    p = plan(old)
    if args.replay:
        archive = load(ARCHIVE)
        with tempfile.TemporaryDirectory() as directory:
            run = asyncio.run(
                conduct(DirectMeter(Path(directory), p, archive["receipts"]), "offline", old)
            )
            require(digest(run) == digest(archive), "replay mismatch")
        print("Verified", digest(run), run["totals"], run["costs"])
    elif args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(p) and not OUT.exists() and not ARCHIVE.exists(),
            "plan changed or already started",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing credentials",
        )
        OUT.mkdir(mode=0o700, parents=True, exist_ok=False)
        write(OUT / "plan.json", p)
        logging.disable(logging.CRITICAL)
        run = asyncio.run(conduct(DirectMeter(OUT, p), key, old))
        ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
        write(ARCHIVE, run)
        print("Complete", run["totals"], run["costs"])
    else:
        print("Offline plan", digest(p))


if __name__ == "__main__":
    main()
