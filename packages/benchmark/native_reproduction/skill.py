"""Probe a verified SkillOpt checkout inside the isolated offline worker only."""

import hashlib
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch


def configuration():
    from scripts.train import load_config, parse_args

    result = {}
    for file in sorted(Path("configs").glob("[a-z]*/default.yaml")):
        cfg = load_config(parse_args(["--config", str(file)]))
        name = file.parent.name
        if cfg["env"] != name or not Path(cfg["skill_init"]).is_file():
            raise ValueError(f"bad environment or seed: {name}")
        # Ignore only a timestamped scratch path. Environment-specific options stay intact.
        cfg.pop("out_root")
        (folder,) = Path("data").glob(name + "_*_split")
        sizes = json.loads((folder / "split_manifest.json").read_text())["counts"]
        ids = set()
        for split in ("train", "val", "test"):
            items = json.loads((folder / split / "items.json").read_text())
            keys = {json.dumps(i, sort_keys=True) for i in items}
            if len(items) != sizes[split] or len(keys) != len(items) or not ids.isdisjoint(keys):
                raise ValueError(f"{name}: invalid {split} manifest")
            ids.update(keys)
        result[name] = {"config": cfg, "manifest": str(folder), "sizes": sizes}
    return result


def simulate(spec, root):
    from skillopt.datasets.base import SplitDataLoader
    from skillopt.engine import trainer
    from skillopt.envs.base import EnvAdapter
    from skillopt.gradient import reflect

    cfg = dict(spec["config"], out_root=str(root))
    # Mount the released IDs at the CLI data path inside the disposable checkout only.
    if spec["manifest"] != cfg["split_dir"]:
        shutil.copytree(spec["manifest"], cfg["split_dir"])
    loader = SplitDataLoader(
        split_dir=cfg["split_dir"], split_mode=cfg["split_mode"], seed=cfg["seed"]
    )
    loader.setup(cfg)
    batches = []
    minibatches = []
    history = []
    budgets = []
    slow = []
    meta = []
    eval_counts = {}

    class Fixture(EnvAdapter):
        def setup(self, cfg):
            super().setup(cfg)
            for name in ("analyst_workers", "failure_only", "minibatch_size", "edit_budget"):
                setattr(self, name, cfg[name])

        @property
        def _env_name(self):
            return cfg["env"]

        def get_dataloader(self):
            return loader

        def build_env_from_batch(self, batch, **kwargs):
            return batch.payload

        def build_train_env(self, *args, **kwargs):
            raise AssertionError("missing official train split")

        def build_eval_env(self, *args, **kwargs):
            raise AssertionError("missing official eval split")

        def get_task_types(self):
            return []

        def rollout(self, env, skill, out_dir, **kwargs):
            # A first real patch improves synthetic selection. Later ties must be rejected.
            phase = os.path.relpath(out_dir, root)
            if phase.endswith("/rollout"):
                batches.append([json.dumps(x, sort_keys=True) for x in env])
            if "test" in phase or "selection_eval" in phase:
                expected = loader.test_items if "test" in phase else loader.val_items
                if sorted(map(str, env)) != sorted(map(str, expected)):
                    raise ValueError(f"unexpected split in {phase}")
                eval_counts[phase] = len(env)
            return [
                {
                    "id": str(i),
                    "hard": int("fixture-rule" in skill or i % 2 == 0),
                    "soft": float("fixture-rule" in skill or i % 2 == 0),
                    "fail_reason": "fixture",
                }
                for i in range(len(env))
            ]

        def reflect(self, results, skill, out_dir, **kw):
            history.append(
                (bool(kw.get("step_buffer_context")), bool(kw.get("meta_skill_context")))
            )
            return super().reflect(results, skill, out_dir, **kw)

    def analyst(skill, batch, *args, **kw):
        minibatches.append(len(batch))
        return {
            "patch": {"edits": [{"op": "append", "content": "fixture-rule"}]},
            "source_type": "success" if batch[0]["hard"] else "failure",
        }

    def merge(*args, **kwargs):
        return {"edits": [{"op": "append", "content": f"fixture-rule-{len(history)}"}]}

    def rank(skill, merged, **kw):
        budgets.append(kw["max_edits"])
        return merged

    def slow_update(skill, prev, curr, items, **kw):
        slow.append(len(items))
        return {"slow_update_content": f"offline slow {len(slow)}"}

    def meta_skill(*args, **kw):
        meta.append(True)
        return {"meta_skill_content": "offline teacher"}

    with (
        patch.multiple(
            reflect, run_error_analyst_minibatch=analyst, run_success_analyst_minibatch=analyst
        ),
        patch.multiple(
            trainer,
            merge_patches=merge,
            rank_and_select=rank,
            run_slow_update=slow_update,
            run_meta_skill=meta_skill,
        ),
    ):
        trainer.ReflACTTrainer(cfg, Fixture()).train()
    records = [json.loads(p.read_text()) for p in sorted(root.glob("steps/*/step_record.json"))]
    # Check the recipe persisted by the upstream trainer, not only the YAML parser.
    from worker import compare

    count = spec["sizes"]["train"]
    steps = (count + cfg["batch_size"] - 1) // cfg["batch_size"]
    saved = json.loads((root / "config.json").read_text())
    saved.pop("out_root")
    compare(
        {
            **spec["config"],
            "train_size": count,
            "steps_per_epoch": steps,
            "samples_per_epoch": count,
            "batches_per_epoch": steps,
        },
        saved,
        f"runtime.{cfg['env']}",
    )

    if len(batches) != steps * cfg["num_epochs"] or len(records) != len(batches):
        raise ValueError("incomplete training")
    for start in range(0, len(batches), steps):
        rows = [x for batch in batches[start : start + steps] for x in batch]
        if len(set(rows)) != len(rows) or set(rows) != {
            json.dumps(x, sort_keys=True) for x in loader.train_items
        }:
            raise ValueError("epoch coverage")
    if (
        not minibatches
        or max(minibatches) > cfg["minibatch_size"]
        or sum(minibatches) != sum(map(len, batches))
    ):
        raise ValueError("reflection coverage")
    return {
        "minibatches": len(minibatches),
        "batch_hash": hashlib.sha256(json.dumps(batches).encode()).hexdigest(),
        "steps": len(batches),
        "train_batches": list(map(len, batches)),
        "edit_budget": budgets,
        "actions": [r["action"] for r in records],
        "slow_pairs": slow,
        "meta_calls": len(meta),
        "history_steps": sum(x for x, y in history),
        "meta_steps": sum(y for x, y in history),
        "eval_counts": eval_counts,
    }
