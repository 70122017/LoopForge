"""Business adapter for the verified upstream SkillOpt recipe, child process only."""

import json
import sys
from pathlib import Path

from scripts.train import load_config, parse_args
from skillopt.engine import trainer
from skillopt.envs.base import EnvAdapter
from skillopt.model import azure_openai
from skillopt.optimizer.meta_skill import format_meta_skill_context
from skillopt_runtime import RECIPE

RUN = Path("run").resolve()


class RecipeError(ValueError):
    """Only field names may cross the pipe when recipe validation fails."""


def check_config(actual, expected):
    for key in actual.keys() | expected.keys():
        if (
            key not in actual
            or key not in expected
            or type(actual[key]) is not type(expected[key])
            or actual[key] != expected[key]
        ):
            raise RecipeError(key)


def configuration(job):
    # Use the upstream CLI even for a custom environment. The six published
    # environments share the same split mode and target token limit.
    source = Path(trainer.__file__).resolve().parents[2]
    if not source.is_relative_to(Path.cwd()):
        raise RuntimeError("Expected private SkillOpt source build")
    lock = job["expected_defaults"]
    args = parse_args(
        [
            "--config",
            str(source / "configs/_base_/default.yaml"),
            "--env",
            "instruction",
            "--out_root",
            str(RUN),
            "--skill_init",
            "initial.md",
            "--split_dir",
            "splits",
            "--split_mode",
            "split_dir",
            "--cfg-options",
            f"env.max_completion_tokens={lock['max_completion_tokens']}",
        ]
    )
    cfg = load_config(args)
    check_config(
        cfg,
        {
            **lock,
            "env": "instruction",
            "out_root": str(RUN),
            "skill_init": "initial.md",
            "split_dir": "splits",
            "train_size": 0,
            "exec_timeout": 120,
        },
    )
    # Models are provided through the parent's metered pipe, never by the
    # upstream provider. A caller may supply its own experiment seed.
    cfg.update(
        seed=job["seed"], optimizer_model="loopforge-optimizer", target_model="loopforge-target"
    )
    size = job["train_count"]
    capacity = cfg["batch_size"] * cfg["accumulation"]
    steps = (size + capacity - 1) // capacity
    if job["rounds"] != steps * cfg["num_epochs"]:
        raise RecipeError("rounds")
    expected = {
        **cfg,
        "train_size": size,
        "samples_per_epoch": size,
        "steps_per_epoch": steps,
        "batches_per_epoch": steps * cfg["accumulation"],
    }
    return cfg, expected


class Batch(list):
    """The trainer iterates the payload when constructing longitudinal pairs."""

    def __init__(self, batch):
        super().__init__(batch.payload)
        self.split = batch.split


class BusinessEnv(EnvAdapter):
    def __init__(self, loader, request, expected):
        self.loader = loader
        self.request = request
        self.expected = expected
        self.step = self.epoch = 0
        self.batches = []
        self.meta_used = set()
        self.meta_context = ""
        self.documents = {}

    def setup(self, cfg):
        super().setup(cfg)
        for name in ("analyst_workers", "failure_only", "minibatch_size", "edit_budget"):
            setattr(self, name, cfg[name])

    def get_task_types(self):
        return ["instruction"]

    def get_dataloader(self):
        return self.loader

    def build_env_from_batch(self, batch, **kwargs):
        return Batch(batch)

    def build_train_env(self, *args, **kwargs):
        raise AssertionError("SkillOpt requires the development split")

    def build_eval_env(self, *args, **kwargs):
        raise AssertionError("SkillOpt requires the selection split")

    def resolved(self):
        actual = json.loads((RUN / "config.json").read_text())
        check_config(actual, self.expected)
        return {k: actual[k] for k in RECIPE}

    def rollout(self, batch, skill_content, out_dir, **kwargs):
        if not self.step:
            # The trainer persists its computed recipe before the first evaluation.
            self.resolved()
        phase = Path(out_dir).name
        if batch.split == "valid_unseen":
            # Keep eval_test enabled for official final validation/promotion. No
            # examples enter this empty split. Only the parent may run acceptance.
            if batch or not phase.startswith("test_eval"):
                raise ValueError("Unexpected test data")
            return []
        positions = [item["id"] for item in batch]
        if batch.split == "valid_seen":
            partition = "validation"
        elif batch.split == "train" and phase in {"rollout_prev", "rollout_curr"}:
            partition = phase
        elif batch.split == "train" and phase == "rollout":
            partition = "train"
            self.step += 1
            self.epoch = (self.step - 1) // self.expected["steps_per_epoch"] + 1
            self.batches.append(positions)
        else:
            raise ValueError("Invalid SkillOpt split")
        rows = self.request(
            "rollout",
            partition=partition,
            positions=positions,
            content=skill_content,
            step=self.step,
            epoch=self.epoch,
            final_validation=phase == "final_selection_eval",
        )
        if [r["id"] for r in rows] != [str(i) for i in positions]:
            raise ValueError("Invalid rollout order")
        if partition != "validation":
            for item, row in zip(batch, rows, strict=True):
                conversation = row.pop("conversation")
                dest = Path(out_dir) / "predictions" / row["id"]
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "conversation.json").write_text(
                    json.dumps(conversation, ensure_ascii=False)
                )
                if partition in {"rollout_prev", "rollout_curr"}:
                    # The upstream pair builder reads the question from the item
                    # and the prediction from the row, keyed by stable split ID.
                    item["question"] = next(
                        m["content"] for m in conversation if m["role"] == "user"
                    )
                    row["predicted_answer"] = next(
                        m["content"] for m in reversed(conversation) if m["role"] == "assistant"
                    )
                    # Slow update and meta-skill share the upstream pair formatter.
                    # It drops reference_text but keeps each failed side's fail_reason.
                    # Reuse the ordinary reflection's exact rendering on development
                    # pairs only, without changing the analyst's grouping signature.
                    if not row["hard"] and "reference_text" in row:
                        reason = row.get("fail_reason", "")
                        row["fail_reason"] = (
                            f"{reason}\n  Development reference: {row['reference_text']}"
                        )
        return rows

    def reflect(self, *args, **kwargs):
        self.meta_context = format_meta_skill_context(kwargs.get("meta_skill_context", ""))
        return super().reflect(*args, **kwargs)

    def chat(self, system, user, stage="optimizer", **kwargs):
        if stage == "analyst" and self.meta_context and self.meta_context in user:
            self.meta_used.add(self.epoch)
        return self.request(
            "chat",
            system=system,
            user=user,
            stage=stage,
            max_completion_tokens=kwargs.get("max_completion_tokens"),
        ), {}

    def observe_slow(self):
        for name, kind in (
            ("inject_empty_slow_update_field", "placeholder"),
            ("replace_slow_update_field", "proposal"),
        ):
            original = getattr(trainer, name)

            def traced(parent, *args, fn=original, kind=kind):
                content = fn(parent, *args)
                # The default trainer renders a proposal twice, first to
                # measure it and again before writing. Report it exactly once.
                if self.epoch not in self.documents:
                    self.documents[self.epoch] = (parent, content)
                    self.request(
                        "slow_document",
                        kind=kind,
                        parent=parent,
                        content=content,
                        epoch=self.epoch,
                        step=self.step,
                    )
                elif self.documents[self.epoch] != (parent, content):
                    raise ValueError("Inconsistent slow update")
                return content

            setattr(trainer, name, traced)

    def epoch_trace(self, stats):
        epoch = stats["epoch"]
        steps = stats["steps"]
        records = [
            json.loads((RUN / f"steps/step_{step:04d}/step_record.json").read_text())
            for step in steps
        ]
        batches = [self.batches[step - 1] for step in steps]
        if sorted(i for batch in batches for i in batch) != list(
            range(self.loader.get_train_size())
        ):
            raise ValueError("Invalid epoch coverage")
        slow = RUN / f"slow_update/epoch_{epoch:02d}"
        pairs = slow / "comparison_pairs.json"
        result = json.loads((slow / "slow_result.json").read_text())
        return {
            "epoch": epoch,
            "steps": steps,
            "batches": batches,
            "edit_budget": [r.get("edit_budget") for r in records],
            "slow_pairs": len(json.loads(pairs.read_text())) if pairs.exists() else 0,
            "slow_action": result["action"],
            "meta_generated": bool(trainer._load_meta_skill_content(str(RUN), epoch)),
            "meta_used": epoch in self.meta_used,
        }


def _no_client_io(event, args):
    # All model I/O must pass through the metered parent API, even if an
    # upstream backend is imported unexpectedly.
    if event in {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    }:
        raise PermissionError("No direct provider calls in the SkillOpt worker")


def run(job, loader, request, trace_patch):
    sys.addaudithook(_no_client_io)
    cfg, expected = configuration(job)
    Path(cfg["skill_init"]).write_text(job["content"], encoding="utf-8")
    env = BusinessEnv(loader, request, expected)
    azure_openai.chat_optimizer = env.chat
    env.observe_slow()
    pool = []
    rank = trainer.rank_and_select

    def observe_rank(skill, patch, **kwargs):
        pool[:] = (patch or {}).get("edits", [])
        return rank(skill, patch, **kwargs)

    trainer.rank_and_select = observe_rank
    trainer.apply_patch_with_report = lambda skill, patch: trace_patch(pool, skill, patch)
    summary = trainer.ReflACTTrainer(cfg, env).train()
    if summary["final_selection_hard"] is None or summary["total_steps"] != job["rounds"]:
        raise ValueError("Incomplete SkillOpt training")
    epochs = [env.epoch_trace(stats) for stats in summary["epoch_stats"]]
    return {
        "recipe": env.resolved(),
        "trace": {
            "epochs": epochs,
            "final_selection_hard": summary["final_selection_hard"],
            "best_selection_hard": summary["best_selection_hard"],
        },
        "steps": summary["total_steps"],
        "best": summary["best_step"],
        "accepted": summary["total_accepts"],
        "rejected": summary["total_rejects"],
        "skipped": summary["total_skips"],
        "best_origin": summary["best_origin"],
        "current_origin": summary["current_origin"],
        "best_content": (RUN / "best_skill.md").read_text(),
        "current_content": trainer._load_skill(str(RUN), summary["total_steps"]),
    }
