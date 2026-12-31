"""Offline SkillOpt 0.2.0 reference worker and scripted responses shared with the site."""

import inspect
import json
import re
import sys
from pathlib import Path

import httpx

from packages.benchmark.materials import digest, load
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from packages.optimizers import check_skillopt
from packages.optimizers.skillopt_review import UnsafeEdit, check_protected
from tests.integration.test_web_skillopt import NEW, OLD, PARTIAL

ROOT = Path(__file__).resolve().parents[2]
TITLE = "# ID formatting"
EVEN = "Pad only even IDs and multiples of five to three digits."
ODD = "Also pad odd IDs to three digits."
NEVER = "Never pad any ID."
TRUNCATED = '{"patch":{"edits":['
EXTRA = {"op": "append", "content": "Preserve leading zeroes."}


def answer(skill, question, scenario):
    n = int(question.rsplit("-", 1)[1])
    correct = "-A-" in question
    if NEW in skill:
        correct = not (scenario == "locked" and question.startswith("locked_test-"))
    elif PARTIAL in skill:
        correct |= n % 2 == 0
    elif EVEN in skill:
        correct = n % 2 == 0 or n % 5 == 0
    elif NEVER in skill:
        correct = False
    if ODD in skill:
        correct |= n % 2 == 1
    return f"{n:03}" if correct else str(n)


def proposal(scenario, step):
    # The script is indexed only by scenario and turn, never by validation or test scores.
    if scenario == "empty":
        return []
    if scenario == "veto" and step == 2:
        return [{"op": "append", "content": ODD}]
    if scenario == "protected":
        return [{"op": "replace", "target": TITLE, "content": "# Changed"}]
    target = PARTIAL if scenario == "inherit" and step == 2 else OLD
    text = {"inherit": PARTIAL, "veto": EVEN, "reject": NEVER}.get(scenario, NEW)
    if step == 2:
        text = NEW
    return [{"op": "replace", "target": target, "content": text}]


class Script:
    """Both transports use this same model. Only inputs actually delivered are saved."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.calls = []
        self.step = 0

    def reply(self, role, system, user):
        if role == "target":
            stage = user.split("-")[0]
            content = answer(system, user, self.scenario)
        elif "Failed Trajectories" in user or "Successful Trajectories" in user:
            failed = "Failed Trajectories" in user
            stage = "failure" if failed else "success"
            if failed:
                self.step += 1
            edits = proposal(self.scenario, self.step) if failed else []
            if self.scenario == "merge" and not failed:
                edits = [EXTRA]
            content = json.dumps({"patch": {"edits": edits, "reasoning": "format"}})
            if failed and self.scenario == "truncated" and self.step == 1:
                content = TRUNCATED
        elif self.scenario == "merge" and "Two pre-merged patch groups" in user:
            stage = "merge"
            content = json.dumps({"edits": [EXTRA, *proposal(self.scenario, self.step)]})
        elif self.scenario == "merge" and "0-based indices" in user:
            stage = "ranking"
            content = json.dumps({"selected_indices": [1]})
        else:
            assert "update-size controller" in system
            stage = "lr"
            content = json.dumps({"learning_rate": 1, "reasoning": "evidence"})
        self.calls.append(
            {"role": role, "stage": stage, "system": system, "user": user, "output": content}
        )
        return content

    def http(self, request):
        assert request.url.host == "offline.invalid"
        data = json.loads(request.content)
        content = self.reply(data["model"], *(m["content"] for m in data["messages"]))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": content},
                        "finish_reason": "length" if content == TRUNCATED else "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    def receipt(self):
        optimizer = [c for c in self.calls if c["role"] == "optimizer"]
        locked = [c for c in self.calls if c["stage"] == "locked_test"]
        if locked:
            assert len(locked) == 4 and self.calls[-4:] == locked
        for call in optimizer:
            for forbidden in ("validation-", "locked_test-", "005", "006", "007", "008", "009"):
                assert forbidden not in call["user"] and forbidden not in call["system"]
            assert not re.search(r"Rejected edits \(score [\d.]", call["user"])
        return {
            "target": len(self.calls) - len(optimizer) - len(locked),
            "optimizer": len(optimizer),
            "locked": len(locked),
            "simulated_tokens": len(self.calls) * 7,
            "calls": [{**c, "system": digest(c["system"])} for c in self.calls],
            "systems": {digest(c["system"]): c["system"] for c in self.calls},
        }


def native(body, script, folder):
    """Run SkillOpt directly. Leave its reflection, patch, history and gate untouched."""
    check_skillopt()
    from skillopt import prompts
    from skillopt.engine.trainer import ReflACTTrainer
    from skillopt.envs.base import EnvAdapter
    from skillopt.gradient.reflect import run_minibatch_reflect
    from skillopt.model import azure_openai

    opt = body["optimizer"]
    budget = BudgetTracker(
        BudgetConfig(
            max_rounds=body["max_rounds"],
            max_target_calls=opt["max_target_calls"],
            max_optimizer_calls=opt["max_optimizer_calls"],
        )
    )
    assert {r["partition"] for r in body["test_cases"]} == {"train", "validation"}
    initial = body["prompt_content"]
    parents = []
    scores = {}

    class Task(EnvAdapter):
        analyst_workers = 1
        failure_only = False
        minibatch_size = 8
        edit_budget = inspect.signature(run_minibatch_reflect).parameters["edit_budget"].default

        def get_task_types(self):
            return ["instruction"]

        def build_train_env(self, batch_size, seed, **kwargs):
            return ["train"] * batch_size

        def build_eval_env(self, env_num, split, seed, **kwargs):
            assert split == "valid_seen"
            return ["validation"] * env_num

        def rollout(self, env_manager, skill_content, out_dir, **kwargs):
            split = env_manager[0]
            if split == "train":
                parents.append(skill_content)
            check_protected(initial, skill_content, opt["protected_text"])
            rows = [r for r in body["test_cases"] if r["partition"] == split]
            assert len(rows) == len(env_manager)
            budget.require_batch(targets=len(rows))
            results = []
            for i, row in enumerate(rows):
                question = row["question"]
                budget.record_call("target")
                got = script.reply("target", skill_content, question)
                correct = int(got == row["expected_answer"])
                result = {"id": str(i), "hard": correct, "soft": float(correct)}
                if split == "train":
                    result.update(
                        task_description=question,
                        reference_text=row["expected_answer"],
                        task_type="skill",
                        n_turns=1,
                    )
                    path = Path(out_dir) / "predictions" / str(i)
                    path.mkdir(parents=True, exist_ok=True)
                    (path / "conversation.json").write_text(
                        json.dumps(
                            [
                                {"role": "user", "content": question},
                                {"role": "assistant", "content": got},
                            ]
                        )
                    )
                results.append(result)
            scores[skill_content, split] = [r["hard"] for r in results]
            return results

    def mock_chat(system, user, **kwargs):
        budget.record_call("optimizer")
        # A rejected step can contain validation scores. Filter at the model boundary.
        user = re.sub(
            r"Rejected edits \(score [^)]*\)", "Rejected edits (score withheld → withheld)", user
        )
        return script.reply("optimizer", system, user), {}

    seed = folder / "initial.md"
    seed.write_text(initial)
    root = folder / "run"
    train_count = sum(q["partition"] == "train" for q in body["test_cases"])
    cfg = {
        "out_root": str(root),
        "skill_init": str(seed),
        "seed": body["optimizer_seed"],
        "optimizer_model": "loopforge-optimizer",
        "target_model": "loopforge-target",
        "num_epochs": 1,
        "accumulation": 1,
        "train_size": body["max_rounds"] * train_count,
        "batch_size": train_count,
        "sel_env_num": len(body["test_cases"]) - train_count,
        "analyst_workers": 1,
        "edit_budget": Task.edit_budget,
        "lr_control_mode": "autonomous",
        "merge_batch_size": 4,
        "skill_update_mode": "patch",
        "use_gate": True,
        "gate_metric": "hard",
        "use_slow_update": False,
        "use_meta_skill": False,
        "eval_test": False,
    }
    stop = "max_rounds_reached"
    # Process-local transport and missing template files only, no trainer overrides.
    prompts._PROMPTS_DIR = str(ROOT / "packages/optimizers/skillopt_prompts")
    azure_openai.chat_optimizer = mock_chat
    try:
        summary = ReflACTTrainer(cfg, Task()).train()
        assert summary["total_steps"] == body["max_rounds"]
    except ResourceBudgetExhausted as exc:
        stop = f"budget_exhausted:{exc.reason}"
    except UnsafeEdit:
        stop = "protected"
    assert budget.state.calls.get("target", 0) + budget.state.calls.get("optimizer", 0) == len(
        script.calls
    )
    steps = []
    retained = initial
    for index, parent in enumerate(parents, 1):
        assert parent == retained
        path = root / "steps" / f"step_{index:04}"
        record = load(path / "step_record.json") if (path / "step_record.json").exists() else {}
        ranked = load(path / "ranked_edits.json") if (path / "ranked_edits.json").exists() else {}
        draft = path / "candidate_skill.md"
        candidate = draft.read_text() if draft.exists() else None
        decision = load(path / "lr_decision.json") if (path / "lr_decision.json").exists() else {}
        statuses = [r["status"] for r in load(path / "edit_apply_report.json")] if ranked else []
        assert all(status.startswith("applied") for status in statuses)
        if record.get("action") in ("accept", "accept_new_best"):
            retained = candidate
        steps.append(
            {
                "parent": parent,
                "edits": ranked.get("edits", []),
                "edit_statuses": statuses,
                "learning_rate": decision.get("learning_rate"),
                "candidate": candidate,
                "development": scores[parent, "train"],
                "validation": scores.get((candidate, "validation")),
                "action": record.get("action", stop),
                "retained": retained,
            }
        )
    if (root / "best_skill.md").exists():
        assert (root / "best_skill.md").read_text() == retained
    return {
        "baseline_validation": scores[initial, "validation"],
        "steps": steps,
        "retained": retained,
        "stop": stop,
        "usage": script.receipt(),
    }


if __name__ == "__main__":
    # The installed trainer configures global backends. Do not leak them into pytest.
    job = json.load(sys.stdin)
    folder = Path(sys.argv[1])
    result = native(job["body"], Script(job["scenario"]), folder)
    (folder / "reference.json").write_text(json.dumps(result, ensure_ascii=False))
