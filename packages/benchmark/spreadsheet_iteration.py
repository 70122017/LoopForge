"""Private worker for the offline two-arm SpreadsheetBench check."""

import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    # The verified checkout must win over the wheel AND the repository's scripts/.
    sys.path[:0] = [str(Path.cwd()), str(Path(__file__).resolve().parents[2])]

    from packages.benchmark.native_reproduction.worker import deny_external

    def offline(event, args):
        if event != "subprocess.Popen":  # guarded separately by spreadsheet_sandbox
            deny_external(event, args)

    sys.addaudithook(offline)

from packages.benchmark import spreadsheet_cases as fixtures
from packages.benchmark.materials import digest
from packages.benchmark.native_reproduction.worker import compare
from packages.evaluation import spreadsheet_report
from packages.evaluation.comparison import fingerprint
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from packages.optimizers import execution, skillopt_runtime


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))


def append(path, value):
    with path.open("a") as f:
        f.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")


def configure(data):
    from scripts.train import load_config, parse_args

    profile = skillopt_runtime.DEFAULTS
    expected = json.loads(profile.read_text())["config"]
    cfg = load_config(parse_args(["--config", "configs/spreadsheetbench/default.yaml"]))
    cfg.pop("out_root")
    compare(
        {**skillopt_runtime.defaults(), **expected["tasks"]["spreadsheetbench"]["config"]},
        json.loads(json.dumps(cfg)),
    )
    # Keep official multi-turn, gate, minibatch, patch, slow update, meta and final val.
    # Local partitions, with one worker for ordered receipts.
    cfg.update(
        split_dir=str(data / "split"),
        data_root=str(data),
        split_mode="split_dir",
        train_size=0,
        workers=1,
        analyst_workers=1,
        target_model="offline-fixture",
        optimizer_model="offline-fixture",
    )
    return cfg


def register(pack, root):
    from skillopt.envs.spreadsheetbench import evaluator, rollout

    if pack["test"]:
        raise ValueError("test split must be empty")
    cases, files = {}, {}
    grader = digest([digest(Path(m.__file__).read_bytes()) for m in (evaluator, rollout, fixtures)])
    for split, part in (
        ("train", "development"),
        ("val", "validation"),
        ("regression", "regression"),
    ):
        for item in pack[split]:
            uid = item["id"]
            if uid in cases:
                raise ValueError("duplicate task")
            folder = rollout._task_details(item, str(root))[-1]
            pairs = rollout._find_test_cases(folder)
            files[uid] = {no: (Path(src), Path(ref)) for no, src, ref in pairs}
            if (
                not pairs
                or len(files[uid]) != len(pairs)
                or {path for pair in files[uid].values() for path in pair}
                != set(Path(folder).glob("*.xlsx"))
            ):
                raise ValueError("incomplete workbook pairs")
            ids = {
                no: {"input_sha": digest(src.read_bytes()), "answer_sha": digest(ref.read_bytes())}
                for no, (src, ref) in files[uid].items()
            }
            cases[uid] = {
                "family": item["family"],
                "partition": part,
                "n_cases": len(pairs),
                "files": ids,
                "input_sha": digest([item, [v["input_sha"] for v in ids.values()]]),
                "answer_sha": digest([v["answer_sha"] for v in ids.values()]),
                "grader_sha": grader,
            }
    return cases, files


def public_pack(data):
    from packages.benchmark.spreadsheet_examples import EXAMPLES
    from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE, prepare

    rows = prepare(DEFAULT_ARCHIVE, Path.cwd(), data)
    by_id = {row["id"]: row for row in rows}
    # Fixed by task semantics, before any grading. All three local partitions
    # come exclusively from SkillOpt's train split. Keep source rows unchanged.
    selected = {
        "train": ("57113", "30930", "43589", "379-36"),
        "val": ("48745", "58499", "31011", "39903"),
        "test": (),
        "regression": ("3413", "325-44", "40892", "42354"),
    }
    if Counter(uid for group in selected.values() for uid in group) != Counter(EXAMPLES.keys()):
        raise ValueError("inconsistent workbook fixtures")
    pack = {}
    for part, uids in selected.items():
        pack[part] = []
        for uid in uids:
            family, protected, _, _ = EXAMPLES[uid]
            pack[part].append({**by_id[uid], "family": family, "protected_position": protected})
    return fixtures.write_splits(data, pack), rows


# Responses simulate one repair, a trade-off, a repair with collateral damage,
# and a regression. The trainer, executor, score and acceptance are never mocked.
ANCHOR = "1. **Explore** the input file: list sheets, inspect headers, check dimensions."
DELTAS = [
    fixtures.SUM_RULE,
    fixtures.COUNT_RULE,
    f"{fixtures.SUM_RULE} {fixtures.COUNT_RULE} {fixtures.DAMAGE_RULE}",
    fixtures.COUNT_RULE,
]


class Simulation:
    def __init__(self, root, cases, budget, *, instructions=None):
        self.root = root
        self.cases = cases
        self.budget = BudgetTracker(budget)
        self.step = 0
        self.phase = ""
        self.parent = ""
        self.stop = None
        self.events = []
        self.payload_bytes = Counter()
        self.instructions = instructions
        self.deltas = DELTAS
        if instructions:
            from packages.benchmark.spreadsheet_examples import RULE_A, RULE_B

            self.deltas = [RULE_A, RULE_B, f"{RULE_A} {RULE_B}", RULE_B]
            if len({v[:60] for v in instructions.values()}) != len(cases):
                raise ValueError("ambiguous public instructions")

    def task_ids(self, messages):
        if not self.instructions:
            payload = json.dumps(messages, ensure_ascii=False)
            return [uid for uid in self.cases if uid in payload]
        # Published numeric IDs occur in unrelated workbooks. Bind the target
        # to the original instruction; also recognize JSON-escaped editor traces.
        text = "\n".join(m["content"] if isinstance(m, dict) else m for m in messages)
        return [
            uid
            for uid, question in self.instructions.items()
            if question[:60] in text or json.dumps(question[:60], ensure_ascii=False)[1:-1] in text
        ]

    def require_targets(self, count):
        try:
            self.budget.require_batch(targets=count)
        except ResourceBudgetExhausted as exc:
            # Upstream catches even the final validation exception. Do not freeze it.
            self.stop = exc
            raise

    def log(self, stage, messages, reply):
        if self.stop:
            raise self.stop
        is_target = stage == "target"
        payload = json.dumps(messages, ensure_ascii=False)
        ids = self.task_ids(messages)
        if is_target:
            if len(ids) != 1 or self.cases[ids[0]]["partition"] != self.partition:
                raise ValueError("target split mismatch")
            if "[POST-EXECUTION VERIFICATION]" in payload or "expected=" in payload:
                raise ValueError("post hoc grader trace in target")
        elif any(self.cases[uid]["partition"] != "development" for uid in ids):
            raise ValueError("non-development task in editor")
        try:
            self.budget.record_call(stage)
        except ResourceBudgetExhausted as exc:
            self.stop = exc
            raise
        event = {
            "index": len(self.events) + 1,
            "step": self.step,
            "phase": self.phase if is_target else stage,
            "stage": stage,
            "tasks": ids,
            "verification": "[POST-EXECUTION VERIFICATION]" in payload,
            "failure_reason": "Failure reason:" in payload,
            "execution_error": "The code raised an error during execution" in payload,
            "cell_feedback": "The following cells have wrong values" in payload,
            "request_sha": fingerprint(messages),
            "reply_sha": fingerprint(reply),
        }
        if stage == "merge":
            # Read only the structured patch array, not stray words in the Skill.
            block = messages[1].rsplit("## Two pre-merged patch groups to combine", 1)[-1]
            groups, _ = json.JSONDecoder().raw_decode(block[block.index("\n[") + 1 :])
            event["suggestion_sources"] = [e["source_type"] for g in groups for e in g["edits"]]
        self.events.append(event)
        # Serialize before upstream appends private post-execution verification to the transcript.
        append(self.root / "requests.jsonl", {**event, "messages": messages, "reply": reply})
        self.payload_bytes["input"] += len(payload.encode())
        self.payload_bytes["output"] += len(reply.encode())
        return reply

    def answer(self, deployment, messages, *args, **kwargs):
        from packages.benchmark.spreadsheet_sandbox import FAIL_SCRIPT, UNCHANGED_SCRIPT

        system = messages[0]["content"]
        if self.instructions:
            from packages.benchmark.spreadsheet_examples import EXAMPLES

            (uid,) = self.task_ids(messages[1:2])
            if self.instructions[uid] not in messages[1]["content"]:
                raise ValueError("changed public task")
            _, _, rule, solution = EXAMPLES[uid]
            code = solution if rule in system else UNCHANGED_SCRIPT
            return self.log("target", messages, f"```python\n{code}\n```")
        code = fixtures.solver(system)
        if (
            self.phase == "rollout"
            and self.partition == "development"
            and self.step == 1
            and len(messages) == 2
        ):
            # Exercise both native retries: execution error and wrong predicted value.
            code = FAIL_SCRIPT if "Units" in messages[1]["content"] else UNCHANGED_SCRIPT
        return self.log("target", messages, f"```python\n{code}\n```")

    def edit(self, system, user, stage="optimizer", **kwargs):
        # An upstream parse/transport fallback may catch this exception. Never
        # present a missed request or failed isolation check as a completed run.
        if self.stop:
            raise self.stop
        try:
            return self._scripted_edit(system, user, stage)
        except Exception as exc:
            self.stop = exc
            raise

    def _scripted_edit(self, system, user, stage):
        old = next(line for line in self.parent.splitlines() if line.startswith(ANCHOR))
        new = ANCHOR + " " + self.deltas[self.step - 1]
        change = {"op": "replace", "target": old, "content": new}
        if stage == "direct":
            response = {"reasoning": "fixture", "prompt": self.parent.replace(old, new)}
        elif stage == "analyst":
            response = {"patch": {"reasoning": "fixture", "edits": [change]}}
        elif stage == "merge":
            response = {"edits": [change], "reasoning": "fixture"}
        elif stage == "ranking":
            response = {"selected_indices": [0]}
        elif stage in ("slow_update", "meta_skill"):
            response = {stage + "_content": f"Check earlier workbook outputs. Pass {self.step}."}
        else:
            raise ValueError(f"unexpected stage {stage}")
        return self.log(stage, [system, user], json.dumps(response)), {}


class Trial:
    """Observe the actual adapter at the same boundary for both optimizers."""

    def __init__(self, arm, cfg, cases, files, budget, *, instructions=None):
        from scripts.train import get_adapter

        self.root, self.cfg = arm, dict(cfg, out_root=str(arm))
        self.root.mkdir()
        self.env = get_adapter(self.cfg)
        self.native = self.env.rollout
        self.env.rollout = self.rollout
        self.sim = Simulation(arm, cases, budget, instructions=instructions)
        self.active_seconds = 0.0
        self.cases, self.files = cases, files
        self.seed = Path(cfg["skill_init"]).read_text()
        self.observations, self.tracks, self.bodies = [], [], {}
        self.parents = []
        self.store(self.seed)

    def store(self, body):
        key = fingerprint(body)
        self.bodies[key] = body
        return key

    def rollout(self, env_manager, skill_content, out_dir, **kwargs):
        if self.sim.stop:
            raise self.sim.stop
        items, folder = list(env_manager), Path(out_dir)
        if folder.name.startswith("test_eval"):
            if items:
                raise ValueError("unexpected test tasks")
            return []  # official eval_test includes final selection, never load a test task
        (part,) = {self.cases[i["id"]]["partition"] for i in items}
        phase = "regression" if part == "regression" else folder.name
        if part != "development" and kwargs.get("use_eval_feedback"):
            raise ValueError("selection answer leakage")
        if part == "regression" and not self.tracks:
            raise ValueError("unfrozen regression")
        if phase == "rollout":
            self.sim.step += 1
            self.sim.parent = skill_content
            self.parents.append(fingerprint(skill_content))
            self.sim.budget.record_round()
        self.sim.phase, self.sim.partition = phase, part
        self.sim.require_targets(len(items))
        results = self.native(items, skill_content, str(folder), **kwargs)
        if self.sim.stop:
            raise self.sim.stop
        if Counter(r["id"] for r in results) != Counter(i["id"] for i in items) or any(
            not r.get("llm_ok") for r in results
        ):
            raise ValueError(f"incomplete rollout: {folder}")
        details = {i["id"]: i for i in items}
        for result in results:
            uid = result["id"]
            trace = folder / "predictions" / str(uid)
            checks = []
            for no, (src, gold) in self.files[uid].items():
                review = fixtures.review_file(details[uid], src, gold, trace / f"{no}_pred.xlsx")
                checks.append({"no": no, **review})
            fields = spreadsheet_report.workbook_fields(result["cases"], checks)
            row = {
                **self.cases[uid],
                **result,
                "body_sha": fingerprint(skill_content),
                "repeat": 1,
                "trace": str(trace.relative_to(self.root.parent)),
                "fields": fields,
                "file_reviews": checks,
                "phase_name": phase,
                "step": self.sim.step,
            }
            append(self.root / "trials.jsonl", row)
            if (
                part == "regression"
                or (phase == "rollout" and self.sim.step == 1)
                or phase == "selection_eval_baseline"
            ):
                self.observations.append(row)
        return results

    def train_official(self):
        from skillopt.engine.trainer import ReflACTTrainer

        summary = ReflACTTrainer(self.cfg, self.env).train()
        if self.sim.stop:
            raise self.sim.stop
        if summary["final_selection_hard"] is None:
            raise ValueError("incomplete official final validation")
        best = self.store(self.seed)
        for step in range(1, summary["total_steps"] + 1):
            folder = self.root / "steps" / f"step_{step:04d}"
            rec = json.loads((folder / "step_record.json").read_text())
            slow = self.root / "slow_update" / f"epoch_{rec['epoch']:02d}" / "slow_result.json"
            action = json.loads(slow.read_text())["action"]
            path = folder / "candidate_skill.md"
            candidate = self.store(path.read_text()) if path.exists() else None
            decision = rec["action"]
            parent = self.parents[step - 1]
            ordinary = candidate if decision.startswith("accept") else parent
            if decision == "accept_new_best":
                best = ordinary
            working = (self.root / "skills" / f"skill_v{step:04d}.md").read_text()
            self.tracks.append(
                {
                    "round": step,
                    "parent": parent,
                    "proposal": candidate,
                    "decision": decision,
                    "ordinary": ordinary,
                    "best": best,
                    "working": self.store(working),
                    "update_kind": "placeholder"
                    if action == "inject_placeholder"
                    else "slow_update",
                    "slow_action": action,
                    "current_origin": rec.get("current_origin"),
                    "best_origin": rec.get("best_origin"),
                    "selection_hard": rec.get("selection_hard"),
                    "selection_soft": rec.get("selection_soft"),
                }
            )
        if len(self.tracks) != self.cfg["num_epochs"]:
            raise ValueError("unexpected number of training batches")
        self.tracks[-1]["best"] = self.store((self.root / "best_skill.md").read_text())
        self.outcome = {
            k: summary[k]
            for k in (
                "best_origin",
                "current_origin",
                "best_selection_hard",
                "final_selection_hard",
            )
        }
        self.outcome["resolved_training"] = {
            key: summary["config"][key] for key in ("train_size", "num_epochs", "steps_per_epoch")
        }

    async def train_direct(self, pack):
        self.env.setup(self.cfg)
        lane = DirectLane(self, pack)
        best = await execution.execute(execution.Direct(lane))
        self.outcome = {
            "best_step": best,
            "best_selection_hard": lane.validation(lane.versions[best]),
        }

    def finish(self, interrupted):
        budget = self.sim.budget.snapshot()
        report = spreadsheet_report.report(
            cases=self.cases,
            seed=fingerprint(self.seed),
            tracks=self.tracks,
            rows=self.observations,
            interrupted=interrupted,
            training_cost=getattr(self, "training_cost", None),
            budget_preview={k: budget[k] for k in ("max_target_calls", "max_optimizer_calls")},
        )
        return {
            "report": report,
            "tracks": self.tracks,
            "selection": getattr(self, "outcome", None),
            "calls": budget["calls"],
            "bytes": self.sim.payload_bytes,
            "active_seconds": None if interrupted else self.active_seconds,
            "budget": {
                key: budget[key]
                for key in ("max_target_calls", "max_optimizer_calls", "rounds_used")
            },
            "stages": Counter(e["stage"] for e in self.sim.events),
            "feedback": [e for e in self.sim.events if e["stage"] != "target"],
        }


class DirectLane:
    """Adapt files to the existing direct baseline. No selection logic here."""

    goal = "Deliver correct workbooks for all inputs. Preserve other cells."

    def __init__(self, trial, pack):
        self.trial = trial
        self.rounds = trial.cfg["num_epochs"]
        self.budget = trial.sim.budget
        self.versions = {0: trial.seed}
        self.validation_cache = {}
        self.train, self.valid = ({i["id"]: i for i in pack[p]} for p in ("train", "val"))

    def validation(self, body):
        from skillopt.utils import compute_score

        if body not in self.validation_cache:
            phase = "selection_eval" if self.validation_cache else "selection_eval_baseline"
            folder = self.trial.root / str(self.trial.sim.step) / phase
            results = self.trial.rollout(self.valid.values(), body, folder)
            self.validation_cache[body] = compute_score(results)
        return self.validation_cache[body][0]

    def feedback(self, step, parent):
        return self.development(parent, phase="rollout")

    def development(self, body, phase="draft"):
        from skillopt.gradient.reflect import fmt_minibatch_trajectories

        step = self.trial.sim.step + (phase == "rollout")
        folder = self.trial.root / str(step) / phase
        results = self.trial.rollout(self.train.values(), body, folder, use_eval_feedback=True)
        return {
            r["id"]: {
                "instruction": self.train[r["id"]]["instruction"],
                "passed": bool(r["hard"]),
                "actual": fmt_minibatch_trajectories([r], str(folder / "predictions")),
                "errors": r["fail_reason"],
                "cases": r["cases"],
            }
            for r in results
        }

    def edit(self, step, stage, messages, parent):
        return self.trial.sim.edit(*messages, stage=stage)[0]

    def record(self, step, parent, content, action, retained):
        self.versions[step] = content
        best = self.trial.store(self.versions[retained])
        hard, soft = self.validation_cache[content]
        self.trial.tracks.append(
            {
                "round": step,
                "parent": fingerprint(self.versions[parent]),
                "proposal": self.trial.store(content),
                "decision": action,
                "ordinary": best,
                "best": best,
                "working": best,
                "selection_hard": hard,
                "selection_soft": soft,
            }
        )


def _offline_clock(codegen_agent):
    # Omit the remote provider's 3s cooldown only in the synthetic transport.
    return patch.object(
        codegen_agent, "time", SimpleNamespace(time=time.time, sleep=lambda _: None)
    )


async def study(root, target_limit, edit_limit, *, public_train=False):
    from skillopt.envs.spreadsheetbench import codegen_agent
    from skillopt.model import azure_openai

    from packages.benchmark import spreadsheet_sandbox

    spreadsheet_sandbox.install(public_train=public_train)
    data = root / "data"
    instructions = None
    if public_train:
        pack, public_rows = public_pack(data)
        instructions = {r["id"]: r["instruction"] for batch in pack.values() for r in batch}
    else:
        pack = fixtures.build_cases(data)
    cfg = configure(data)
    cases, files = register(pack, data)
    seed = fingerprint(Path(cfg["skill_init"]).read_text())
    spreadsheet_report.plans(cases, seed, {seed}, 1)
    save(root / "manifest.json", cases)
    limits = BudgetConfig(
        max_rounds=cfg["num_epochs"], max_target_calls=target_limit, max_optimizer_calls=edit_limit
    )
    arms = {}
    result = {
        "mode": "public_train_offline" if public_train else "synthetic_offline",
        "revision": skillopt_runtime.REVISION,
        "archive_sha": skillopt_runtime.SHA256,
        "seed": seed,
        "real_calls": 0,
        "paid_cny": 0,
        "config": cfg,
        "status": "complete",
        "test": {"status": "unmeasured", "trials": 0},
    }
    with _offline_clock(codegen_agent):
        try:
            for name in ("direct", "skillopt"):
                started = time.monotonic()
                arm = arms[name] = Trial(
                    root / name, cfg, cases, files, limits, instructions=instructions
                )
                with (
                    patch.object(codegen_agent, "_chat_call", arm.sim.answer),
                    patch.object(azure_openai, "chat_optimizer", arm.sim.edit),
                ):
                    if name == "direct":
                        await arm.train_direct(pack)
                    else:
                        arm.train_official()
                arm.active_seconds = time.monotonic() - started
                arm.training_cost = arm.sim.budget.snapshot()
                save(
                    arm.root / "frozen.json",
                    {
                        "seed": seed,
                        "bodies": arm.bodies,
                        "tracks": arm.tracks,
                        "selection": arm.outcome,
                    },
                )
            for arm in arms.values():
                arm.sim.budget.require_batch(targets=len(pack["regression"]) * len(arm.bodies))
            for arm in arms.values():
                started = time.monotonic()
                with patch.object(codegen_agent, "_chat_call", arm.sim.answer):
                    for key, body in arm.bodies.items():
                        arm.rollout(pack["regression"], body, arm.root / "regression" / key)
                arm.active_seconds += time.monotonic() - started
        except ResourceBudgetExhausted as exc:
            result.update(status="interrupted", reason=exc.reason)
    result["arms"] = {
        name: arm.finish(result["status"] != "complete") for name, arm in arms.items()
    }
    if public_train and result["status"] == "complete":
        from packages.benchmark.spreadsheet_audit import audit

        # These controls include local regression items. Never consult them
        # until both optimizers have frozen and the comparison is over.
        checks = audit(public_rows, data, control_dir=root / "controls")
        save(root / "audit.json", checks)
        result["public_train"] = {k: v for k, v in checks.items() if k != "rows"}
        result["public_train"]["partitions"] = dict(Counter(c["partition"] for c in cases.values()))
        if checks["invalid"] or checks["byte_identical"] != len(public_rows):
            result["status"] = "incomplete_controls"
    save(root / "report.json", result)


def workbook_pair(root: Path, ids: list[str]):
    """Run the pinned codegen rollout, without a trainer or gold feedback."""
    from skillopt.envs.spreadsheetbench import codegen_agent, rollout

    from packages.benchmark import spreadsheet_sandbox
    from packages.benchmark.spreadsheet_examples import workbook_bodies

    spreadsheet_sandbox.install(public_train=True)
    data = root / "data"
    pack, _ = public_pack(data)
    cfg = configure(data)
    cases, _ = register(pack, data)
    save(root / "manifest.json", cases)
    tasks = {r["id"]: r for batch in pack.values() for r in batch}
    sim = Simulation(
        root, cases, BudgetConfig(), instructions={k: r["instruction"] for k, r in tasks.items()}
    )
    bodies = workbook_bodies(Path(cfg["skill_init"]).read_text())
    rows = []
    with _offline_clock(codegen_agent), patch.object(codegen_agent, "_chat_call", sim.answer):
        for uid in ids:
            sim.partition = cases[uid]["partition"]
            for variant, body in bodies.items():
                sim.phase = variant
                result = rollout.process_one_codegen(
                    tasks[uid],
                    str(data),
                    str(root / variant),
                    body,
                    mode=cfg["mode"],
                    max_turns=cfg["max_turns"],
                    use_eval_feedback=False,
                )
                if not result["exec_ok"] or result["n_cases"] != 1 or result["n_turns"] != 1:
                    raise ValueError("incomplete offline workbook execution")
                (verdict,) = result["cases"]
                product = root / variant / "predictions" / uid / "1_pred.xlsx"
                rows.append(
                    {
                        "id": uid,
                        "variant": variant,
                        "body_sha": digest(body.encode()),
                        "script_sha": digest((product.parent / "code.py").read_bytes()),
                        "file": str(product.relative_to(root)),
                        "output_sha": digest(product.read_bytes()),
                        "official_ok": result["ok"],
                        "reason": verdict["reason"],
                    }
                )
    save(root / "workbooks.json", rows)


if __name__ == "__main__":
    if sys.argv[2] == "workbooks":
        workbook_pair(Path(sys.argv[1]), sys.argv[3:])
    else:
        asyncio.run(
            study(
                Path(sys.argv[1]),
                int(sys.argv[2]),
                int(sys.argv[3]),
                public_train=sys.argv[4] == "public",
            )
        )
