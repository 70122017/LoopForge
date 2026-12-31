"""Business I/O for the pinned SkillOpt recipe. Selection belongs to ReflACTTrainer."""

import math

from packages.optimizers import execution, skillopt_runtime

PROFILE = "official_defaults"


def file_text(content: str) -> str:
    """Text returned by the trainer's open(..., newline=None) on Markdown readback."""
    return content.replace("\r\n", "\n").replace("\r", "\n")


def steps_for(count: int) -> int:
    if count < 1:
        raise ValueError("SkillOpt 需要开发题")
    cfg = skillopt_runtime.defaults()
    return cfg["num_epochs"] * math.ceil(count / (cfg["batch_size"] * cfg["accumulation"]))


def minimum_target_calls(recipe, validation_count):
    """Mandatory rollouts only. Candidate cache hits and the final retest vary."""
    epochs, count = recipe["num_epochs"], recipe["train_size"]
    pairs = epochs - 1 if recipe["use_slow_update"] else 0
    return validation_count + count * epochs + 2 * pairs * min(count, recipe["slow_update_samples"])


def preview(count, seed=None):
    """Verify the archive before any shared model call and bind the plan to its defaults."""
    skillopt_runtime.source_bytes()
    cfg = skillopt_runtime.defaults()
    total = steps_for(count)
    cfg.update(train_size=count, steps_per_epoch=total // cfg["num_epochs"])
    if seed is not None:
        cfg["seed"] = seed
    return {
        "profile": PROFILE,
        "revision": skillopt_runtime.REVISION,
        "recipe": {k: cfg[k] for k in skillopt_runtime.RECIPE},
    }


def _positions(event, size):
    ids = event["positions"]
    if (
        not ids
        or any(type(i) is not int or not 0 <= i < size for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("SkillOpt 题号越界或重复")
    return ids


def output_limits(event, authorized):
    """A transport without a token parameter must not claim an effective ceiling."""
    requested = event.get("max_completion_tokens")
    for limit in (requested, authorized):
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("SkillOpt 输出上限无效")
    effective = min(requested, authorized) if requested and authorized else authorized
    return {"requested": requested, "authorized": authorized, "effective": effective}


async def train(
    *, prompt, train_ids, validation_ids, seed, rollout, chat, observe, parallel_analysts=False
):
    """Validate both sides of the private pipe before model I/O and before publishing."""
    cfg = skillopt_runtime.defaults()
    n = len(train_ids)
    total = steps_for(n)
    per_epoch = total // cfg["num_epochs"]
    starts = []
    batches = []
    pairs = {}
    scores = {}
    rollout_count = 0
    final_batch = None
    step = 0
    current = prompt
    candidate = None
    origin = "initial_skill"
    versions = {origin: prompt}

    async def handle(event):
        nonlocal step, current, candidate, origin, rollout_count, final_batch
        kind = event["event"]
        if kind == "rollout":
            part = event["partition"]
            content = event["content"]
            source = origin
            valid = part == "validation"
            positions = _positions(event, len(validation_ids) if valid else n)
            if valid:
                if positions != list(range(len(validation_ids))) or content not in (
                    current,
                    candidate,
                ):
                    raise ValueError("SkillOpt 验证稿或验证题不匹配")
                if content == candidate:
                    source = f"step_{step:04d}"
            elif part == "train":
                if step >= total or content != current:
                    raise ValueError("SkillOpt 开发父稿或步数不匹配")
                if step % per_epoch == 0:
                    starts.append(origin)
                    batches.append([])
                used = {x for batch in batches[-1] for x in batch}
                if used.intersection(positions) or len(positions) != min(
                    cfg["batch_size"], n - len(used)
                ):
                    raise ValueError("SkillOpt 周期内开发批次不完整")
                batches[-1].append(positions)
                step += 1
                candidate = None
            elif part in {"rollout_prev", "rollout_curr"}:
                epoch = len(batches)
                if (
                    step % per_epoch
                    or epoch < 2
                    or len(positions) != min(n, cfg["slow_update_samples"])
                ):
                    raise ValueError("SkillOpt 跨周期抽样异常")
                pair = pairs.setdefault(epoch, [])
                if (part == "rollout_prev" and pair) or (
                    part == "rollout_curr" and (pair != [positions] or content != current)
                ):
                    raise ValueError("SkillOpt 跨周期作答没有配对")
                if part == "rollout_prev":
                    source = starts[-1]
                    # Only the previous skill is read back from disk. In-memory
                    # candidates, gates and cache keys still use exact text.
                    if file_text(versions[source]) != content:
                        raise ValueError("SkillOpt 上周期版本不符")
                pair.append(positions)
            else:
                raise ValueError("SkillOpt 未知分区")
            rows = await rollout({**event, "origin": source, "step": step, "epoch": len(batches)})
            if [r["id"] for r in rows] != list(map(str, positions)):
                raise ValueError("SkillOpt 作答顺序与抽样不符")
            if valid:
                # Both adapters append one ledger batch per actual rollout. A native
                # cache hit has no rollout and must point back to the original one.
                scores[content] = sum(r["hard"] for r in rows) / len(rows), rollout_count
                if event["final_validation"]:
                    final_batch = rollout_count
            rollout_count += 1
            return rows
        if kind == "chat":
            return await chat({**event, "step": step, "parent": current, "epoch": len(batches)})
        parent = origin
        if kind == "edits":
            candidate = event["content"]
        elif kind == "gate":
            if event["step"] != step or event["parent"] != current or candidate not in scores:
                raise ValueError("SkillOpt 选稿依据不完整")
            score, batch = scores[candidate]
            execution.verify_gate(event, candidate, score)
            event = {**event, "validation_batch": batch}
            if event["action"] != "reject":
                current = candidate
                origin = f"step_{step:04d}"
                versions[origin] = current
            candidate = None
        elif kind == "slow_document":
            if event["parent"] != current or step % per_epoch or event["epoch"] != len(batches):
                raise ValueError("SkillOpt 慢更新父稿不符")
            prefix = "slow_update_placeholder" if event["kind"] == "placeholder" else "slow_update"
            origin = f"{prefix}_epoch_{len(batches):02d}"
            current = event["content"]
            versions[origin] = current
        elif kind != "history":
            raise ValueError(f"SkillOpt 未知事件 {kind}")
        await observe(
            {
                **event,
                "step": event.get("step", step),
                "epoch": len(batches),
                "origin": f"step_{step:04d}" if kind in ("edits", "gate") else origin,
                "parent_origin": parent,
                "current_origin": origin,
            }
        )
        return True

    result = await execution.execute(
        execution.SkillOpt(
            prompt=prompt,
            train=train_ids,
            validation=validation_ids,
            seed=seed,
            rounds=total,
            handle=handle,
            options={"profile": PROFILE, "parallel_analysts": parallel_analysts},
        )
    )
    recipe = result["recipe"]
    expected = {**cfg, "seed": seed, "steps_per_epoch": per_epoch, "train_size": n}
    for key in skillopt_runtime.RECIPE:
        if type(recipe.get(key)) is not type(expected[key]) or recipe[key] != expected[key]:
            raise ValueError(f"SkillOpt 生效配置偏差 {key}")
    trace = result["trace"]
    if (
        step != total
        or result["steps"] != total
        or len(batches) != cfg["num_epochs"]
        or [e["batches"] for e in trace["epochs"]] != batches
        or any(len(pairs.get(i, [])) != 2 for i in range(2, len(batches) + 1))
    ):
        raise ValueError("SkillOpt 实际周期与分批轨迹不完整")
    if (
        origin != result["current_origin"]
        or file_text(current) != result["current_content"]
        or result["best_origin"] not in versions
        or file_text(versions[result["best_origin"]]) != result["best_content"]
        or trace["final_selection_hard"] is None
        or trace["best_selection_hard"] is None
    ):
        raise ValueError("SkillOpt 最终验证或版本来源不完整")
    final_score, final_source = scores[current]
    best_score, best_source = scores[versions[result["best_origin"]]]
    if (
        final_score != trace["final_selection_hard"]
        or best_score != trace["best_selection_hard"]
        or (final_batch is not None and final_source != final_batch)
    ):
        raise ValueError("SkillOpt 末次验证与原始批次不匹配")
    return {
        **result,
        "profile": PROFILE,
        "revision": skillopt_runtime.REVISION,
        "best_validation_batch": best_source,
        "final_validation_batch": final_source,
        "final_validation_reused": final_batch is None,
    }
