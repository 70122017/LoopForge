"""Research adapters for simulated and live runs. The official engines own proposal handling and selection."""

import asyncio

from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration import numeric_tolerance
from packages.evaluation.skill_bundle import encode
from packages.optimizers import OptimizerPlan, execution, skillopt_business


def reflection_reference(reference, grader, *, answer=None):
    """Both official Markdown renderers strip bare text. Keep exact values quoted."""
    if grader != "exact":
        return reference
    # GEPA already receives a JSON-encoded answer. SkillOpt also needs a quoted
    # copy of the assistant turn, without altering the recorded conversation.
    return encode(reference if answer is None else {"reference": reference, "answer": answer})


def development_text(reference, actual, *, skillopt_grader=None):
    """Keep both raw strings in the evidence even when the formatter needs JSON."""
    row = {"reference": reference, "actual": actual}
    if skillopt_grader is not None and skillopt_grader.kind == "exact":
        row["grader"] = skillopt_grader.kind
    if tolerance := numeric_tolerance(skillopt_grader):
        # Cross-epoch comparison retains fail_reason, not task_description.
        row["numeric_tolerance"] = tolerance
    return row


def failure_reason(row):
    """SkillOpt groups by the text before the first ASCII colon."""
    fields = sorted((e["field"], e["status"]) for e in row["errors"])
    # JSON escaping keeps arbitrary field names distinct and single-line.
    signature = encode(fields).replace(":", r"\u003a")
    detail = {"errors": row["errors"], "correct_fields": row["correct_fields"]}
    if "numeric_tolerance" in row:
        detail["numeric_tolerance"] = row["numeric_tolerance"]
    if "business_risks" in row:
        detail["business_risks"] = row["business_risks"]
    if "development_progress" in row:
        detail["development_progress"] = row["development_progress"]
    # Strict JSON reports typed field errors without a separate whole-answer reason.
    reason = row["reason"] or "field_mismatch"
    return f"{reason}{signature}: {encode(detail)}"


def gepa_development(rows, *, parent=None):
    """Render the same field-level evidence in both GEPA entry points."""
    if parent is not None:
        if list(rows) != list(parent.training_ids):
            raise ValueError("GEPA parent batch mismatch")
        parent.development_feedback = {
            uid: encode(r["development_progress"]) if "development_progress" in r else ""
            for uid, r in rows.items()
        }
    return [
        encode(
            {
                "answer": r["actual"],
                "errors": r["errors"],
                "correct_fields": r["correct_fields"],
                **({"business_risks": r["business_risks"]} if "business_risks" in r else {}),
            }
        )
        for r in rows.values()
    ], [float(r["passed"]) for r in rows.values()]


async def gepa(lane):
    previous_attempt = None
    validations = {}
    grader = lane.bundle.config.grader

    async def evaluate(attempt, content, ids, training):
        nonlocal previous_attempt
        if not training:
            values = lane.validation_scores(content, observe=True)
            if attempt:
                lane.batches[-1]["round"] = attempt.number
                validations[attempt.number] = {
                    "validation": values,
                    "validation_batch": len(lane.batches) - 1,
                }
            return [None] * len(ids), [values[i] for i in ids]
        # The official adapter captures trajectories only for the parent.
        if attempt.number not in lane.sources:
            if list(ids) != list(attempt.training_ids):
                raise ValueError("GEPA parent batch mismatch")
            # GEPA records pool admissions during search, but exports its lineage
            # only after search. Pool entry 1 can differ from the current best.
            if previous_attempt is not None and previous_attempt.accepted_index == 1:
                lane.first_entry = (previous_attempt.number, fingerprint(previous_attempt.proposal))
            previous_attempt = attempt
            rows = lane.feedback(attempt.number, content, ids)
            return gepa_development(rows, parent=attempt)
        return gepa_development(lane.development(content, ids))

    async def reflect(messages, attempt):
        return lane.edit(attempt.number, "gepa", messages, None)

    def parent_cached(content):
        return all(fingerprint(lane.request(content, uid)) in lane.cache for uid in lane.train)

    run = await execution.execute(
        execution.Gepa(
            prompt=lane.versions[0],
            train=[
                (i, (lane.question(i), reflection_reference(lane.reference(i), grader)))
                for i in lane.train
            ],
            validation=lane.valid,
            evaluate=evaluate,
            reflect=reflect,
            plan=OptimizerPlan(engine="gepa", selection="current_best"),
            budget=lane.budget,
            seed=lane.seed,
            goal=lane.goal,
            full_batch=True,
            parent_cached=parent_cached,
        )
    )
    result, pool, stop = run.result, run.pool, run.stop
    for row in run.history:
        a = row.attempt
        lane.record(
            a.number,
            pool[a.parent],
            a.proposal,
            a.reason,
            pool[row.best],
            pool_index=a.accepted_index,
            **validations.get(a.number, {}),
        )
    if stop != "max_rounds":
        raise ValueError("incomplete GEPA search")
    lane.native = {
        "stop": stop,
        "metric_calls": result.total_metric_calls,
        "best_idx": result.best_idx,
        "pool": pool,
    }
    return pool[result.best_idx]


async def skillopt(lane):
    if lane.skillopt_profile == "legacy":
        return await _legacy_skillopt(lane)
    if lane.skillopt_profile != skillopt_business.PROFILE:
        raise ValueError("unknown SkillOpt profile")
    return await _business_skillopt(lane)


def skillopt_trajectory(position, row, goal, kind):
    """SkillOpt groups failures by signature and reads successful examples via Task."""
    item = execution.score_row(position, float(row["passed"]))
    execution.add_trajectory(
        item,
        row["question"],
        row["actual"],
        reflection_reference(row["reference"], row.get("grader"), answer=row["actual"]),
        description=goal,
        kind=kind,
    )
    if not row["passed"]:
        item["fail_reason"] = failure_reason(row)
    else:
        # Keep progress last for the subscription comparison's no-progress digest.
        for field in ("business_risks", "development_progress"):
            if field in row:
                item["task_description"] += f"\n{field} " + encode(row[field])
    return item


async def _legacy_skillopt(lane):
    """Archived single-epoch protocol with the old response and evidence format."""
    step = current = 0
    candidate = None

    async def handle(event):
        nonlocal current, step, candidate
        name = event["event"]
        if name == "rollout":
            content = event["content"]
            if event["partition"] == "validation":
                return [
                    execution.score_row(i, v)
                    for i, v in enumerate(lane.validation_scores(content).values())
                ]
            if event["partition"] != "train" or content != lane.versions[current]:
                raise ValueError("unexpected SkillOpt parent or partition")
            if step > len(lane.steps):
                lane.record(step, current, candidate, "skip", current)
            step += 1
            candidate = None
            return [
                skillopt_trajectory(i, r, lane.goal, "skill")
                for i, r in enumerate(lane.feedback(step, content).values())
            ]
        if name == "chat":
            return lane.edit(
                step, event["stage"], [event["system"], event["user"]], lane.versions[current]
            )
        if name in {"edits", "lr_decision", "history"}:
            if name == "edits":
                candidate = event["content"]
            lane.events.append(
                {"step": step, "event": name, "sha": fingerprint(event), "detail": event}
            )
            return True
        if name != "gate" or event["step"] != step or event["parent"] != lane.versions[current]:
            raise ValueError("unexpected SkillOpt event or lineage")
        if candidate not in lane.validation_cache:
            raise ValueError("SkillOpt validation mismatch")
        execution.verify_gate(event, candidate, lane.validation(candidate))
        retained = current if event["action"] == "reject" else step
        lane.record(step, current, candidate, event["action"], retained)
        current = retained
        return True

    result = await execution.execute(
        execution.SkillOpt(
            prompt=lane.versions[0],
            train=lane.train,
            validation=lane.valid,
            rounds=lane.rounds,
            seed=lane.seed,
            handle=handle,
            options={"profile": "legacy", "epochs": 1, "slow_samples": 0},
        )
    )
    if step > len(lane.steps):
        lane.record(step, current, candidate, "skip", current)
    if (
        result["steps"] != step
        or result["current_content"] != lane.versions[current]
        or result["best_content"] != lane.versions[result["best"]]
    ):
        raise ValueError("SkillOpt final version mismatch")
    lane.native = {k: result[k] for k in ("steps", "accepted", "rejected", "skipped", "best")}
    return result["best"]


async def _business_skillopt(lane):
    """Map ordinary proposals and epoch-end documents to distinct, durable identities."""
    parallel = getattr(lane.model, "parallel_analysts", False)
    step = 0
    parent = incumbent = 0
    candidate = None
    origins = {"initial_skill": 0}
    cross = []

    def finish_skip():
        if step > len(lane.steps):
            lane.record(step, parent, candidate, "skip", parent, incumbent=incumbent)

    async def rollout(event):
        nonlocal step, parent, candidate
        part, body, positions = event["partition"], event["content"], event["positions"]
        if part == "validation":
            values = lane.validation_scores(body, observe=True)
            lane.batches[-1].update(
                origin=event["origin"], final_validation=event["final_validation"]
            )
            return [execution.score_row(i, values[lane.valid[i]]) for i in positions]
        ids = [lane.train[i] for i in positions]
        if part == "train":
            finish_skip()
            step = event["step"]
            parent = origins[event["origin"]]
            candidate = None
            rows = lane.feedback(step, body, ids)
        else:
            finish_skip()
            rows = lane.development(body, ids, fresh=True)
            cross.append(
                {
                    "phase": part,
                    "step": step,
                    "epoch": event["epoch"],
                    "origin": event["origin"],
                    "batch": len(lane.batches) - 1,
                    "batch_sha": fingerprint(lane.batches[-1]),
                }
            )
        return [
            skillopt_trajectory(i, rows[uid], lane.goal, lane.target)
            for i, uid in zip(positions, ids, strict=True)
        ]

    async def chat(event):
        messages = [event["system"], event["user"]]
        stage = event["stage"]
        if stage in ("slow_update", "meta_skill"):
            # These prompts compare two end-of-epoch skills, not the ordinary step's parent.
            finish_skip()
            lane.check_messages(messages)
            lane.budget.record_call("optimizer")
            source, records = event["parent"], cross
            record = {
                "epoch": event["epoch"],
                "step": step,
                "phase": stage,
                "request_sha": fingerprint(messages),
                "parent_sha": fingerprint(source),
                "messages": messages,
            }
        else:
            source, record = lane.prepare_edit(step, stage, messages, lane.versions[parent])
            records = lane.edits
        limits = skillopt_business.output_limits(
            event, getattr(lane.model, "editor_max_tokens", None)
        )
        options = {"max_tokens": limits["effective"]} if limits["effective"] else {}
        # Only the blocking transport crosses threads. The event loop owns
        # the ledger and the current step until all its analysts have replied.
        args = (step, stage, messages, source)
        if parallel and stage == "analyst":
            answer = await asyncio.to_thread(lane.model.edit, *args, **options)
        else:
            answer = lane.model.edit(*args, **options)
        if getattr(lane.model, "record_output_limits", True):
            record["output_limits"] = limits
        records.append({**record, "response": answer})
        return answer

    async def observe(event):
        nonlocal candidate, incumbent
        kind = event["event"]
        if kind == "edits":
            candidate = event["content"]
        elif kind == "gate":
            if event["action"] == "accept_new_best":
                incumbent = step
            origins[event["origin"]] = step
            retained = origins[event["current_origin"]]
            lane.record(
                step,
                parent,
                candidate,
                event["action"],
                retained,
                incumbent=incumbent,
                validation_batch=event["validation_batch"],
                validation=lane.validation_cache[candidate],
            )
        elif kind == "slow_document":
            finish_skip()
            origins[event["origin"]] = event["origin"]
            lane.versions[event["origin"]] = event["content"]
        lane.events.append(
            {"step": step, "event": kind, "sha": fingerprint(event), "detail": event}
        )

    result = await skillopt_business.train(
        prompt=lane.versions[0],
        parallel_analysts=parallel,
        train_ids=lane.train,
        validation_ids=lane.valid,
        seed=lane.seed,
        rollout=rollout,
        chat=chat,
        observe=observe,
    )
    finish_skip()
    lane.native = {k: v for k, v in result.items() if k not in ("current_content", "best_content")}
    lane.native.update(cross=cross, origins=origins)
    return origins[result["best_origin"]]
