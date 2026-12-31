"""Estimate one path with distinct proposals and each engine's parent reuse."""

from math import ceil

from packages.loop_core.budget import gepa_round_targets
from packages.optimizers import skillopt_business


def reference_calls(counts, engine, rounds, training=None):
    dev, valid = counts["train"], counts["validation"]
    seed = dev + valid
    epochs = None
    slow_answers = slow = meta = 0
    minimum_answers = seed
    minimum_edits = rounds if engine == "direct" else 0
    extra_validation = rounds * valid
    reference_answers = (rounds + 1) * seed
    reference_edits = rounds
    if engine == "skillopt":
        cfg = training["recipe"]
        epochs = cfg["num_epochs"]
        rounds = skillopt_business.steps_for(dev)
        slow = epochs - 1 if cfg["use_slow_update"] else 0
        meta = epochs - 1 if cfg["use_meta_skill"] else 0
        minimum_answers = skillopt_business.minimum_target_calls(cfg, valid)
        slow_answers = minimum_answers - valid - dev * epochs
        # Each ordinary rollout reflects in non-empty minibatches. Separating
        # errors from successes can increase this count. Merge/rank are conditional.
        batch, mini = cfg["batch_size"], cfg["minibatch_size"]
        sizes = [min(batch, dev - offset) for offset in range(0, dev, batch)]
        analysts = sum(ceil(n / mini) for n in sizes)
        minimum_edits = (0 if cfg["failure_only"] else epochs * analysts) + slow + meta
        # One possible non-cached path: new ordinary and slow candidates plus
        # the trainer's final independent selection pass.
        extra_validation = (rounds + slow + int(cfg["eval_test"])) * valid
        reference_answers = minimum_answers + extra_validation
        balanced = [ceil((n // 2) / mini) + ceil((n - n // 2) / mini) for n in sizes]
        reference_edits = epochs * sum(m + int(m > 1) for m in balanced) + slow + meta
    elif engine not in ("direct", "gepa"):
        raise ValueError("unsupported budget engine")
    target_capacity = minimum_answers
    if engine == "gepa":
        # Seed validation, then one uncached round. In a frozen full-batch
        # run all pool members have development answers from then on.
        target_capacity = valid + gepa_round_targets(dev, valid, parent_cached=False)
        reference_answers = target_capacity + (rounds - 1) * gepa_round_targets(
            dev, valid, parent_cached=True
        )
    return {
        "engine": engine,
        "epochs": epochs,
        "ordinary_steps": rounds,
        "minimum": {"target": minimum_answers, "optimizer": minimum_edits},
        "required_target_capacity": target_capacity,
        "slow_pair_answers": slow_answers,
        "slow_updates": slow,
        "meta_updates": meta,
        "dynamic_validation_max": extra_validation,
        "reference": {"target": reference_answers, "optimizer": reference_edits},
    }
