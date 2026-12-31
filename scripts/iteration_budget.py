"""Preflight the existing four-cycle recipe without changing any engine policy."""

from apps.api.app.iteration_offline import answer_model, initial_body, request_body
from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_budget import reference_calls
from packages.loop_core.budget import BudgetConfig, BudgetTracker, ResourceBudgetExhausted
from scripts.codex_transport import skillopt_peers


def seed_requests(bundle, spec, arms):
    """Count possible shared seed requests using the actual input, not just case IDs."""
    api = answer_model(bundle, spec)
    body = initial_body(bundle)
    return len(
        {
            (uid, fingerprint(request_body(bundle, target, body, uid, api=api)))
            for target in {arm["target"] for arm in arms}
            for uid, item in bundle.items.items()
            if spec["families"][item.family] in {"train", "validation"}
        }
    )


def _require(tracker, detail, targets, edits=0):
    try:
        tracker.require_batch(targets=targets, optimizer=edits)
    except ResourceBudgetExhausted as exc:
        exc.add_note(detail)
        raise


def _lane(plan, engine):
    lane = reference_calls(plan["partitions"], engine, plan["rounds"], plan.get("skillopt_training"))
    target_capacity = lane["required_target_capacity"]
    minimum_edits = lane["minimum"]["optimizer"]
    limits = plan["per_lane"]
    tracker = BudgetTracker(
        BudgetConfig(max_target_calls=limits["target"], max_optimizer_calls=limits["optimizer"])
    )
    _require(
        tracker,
        f"{engine} requires target_limit>={target_capacity} and edit_limit>={max(1, minimum_edits)}",
        target_capacity,
        minimum_edits,
    )
    return lane


def forecast(plan, arms):
    """Count a shared receipt only once globally but against each lane's logical cap."""
    parts = plan["partitions"]
    dev, valid = parts["train"], parts["validation"]
    seed = dev + valid
    acceptance = plan["acceptance"]
    held = parts["locked_test"] * acceptance["repeats"]
    reserved = acceptance["target"]
    cap = plan["session_limit"]
    per_lane = plan["per_lane"]
    lanes = {}
    followers = skillopt_peers(arms)
    minimum_target = plan["distinct_seed_requests"]
    minimum_edits = 0
    shared_seed = len(arms) * seed - minimum_target
    shared_prefix = reference_training = reference_aliases = 0
    warnings = []
    for arm in arms:
        target, key, engine = arm["target"], arm["id"], arm["engine"]
        group = lanes.setdefault(target, {})
        cost = _lane(plan, engine)
        reference_training += sum(cost["reference"].values())
        if any(cost["reference"][k] > v for k, v in per_lane.items()):
            warnings.append(f"{target}/{key}: reference exceeds lane capacity")
        if engine == "skillopt" and key in followers:
            # If no actual request changes, every mandatory call can be shared.
            # Count only a second-cycle fork in the reference scenario.
            recipe = plan["skillopt_training"]["recipe"]
            if recipe["steps_per_epoch"] == 1:
                ordinary = (
                    cost["reference"]["optimizer"] - cost["slow_updates"] - cost["meta_updates"]
                )
                shared_prefix += ordinary // cost["ordinary_steps"] + valid + dev
                reference_aliases += 1
        else:
            minimum_target += cost["minimum"]["target"] - seed
            minimum_edits += cost["minimum"]["optimizer"]
        group[key] = cost

    minimum_training = minimum_target + minimum_edits
    minimum_acceptance = len(lanes) * held
    # At most one original per target plus each arm's non-original milestones.
    # Actual aliases are deduplicated by acceptance_budget after the freeze.
    new_bodies = min(plan["rounds"], len(acceptance["snapshots"]) - 1)
    maximum_acceptance = minimum_acceptance + len(arms) * new_bodies * held
    _require(
        BudgetTracker(BudgetConfig(max_target_calls=reserved)),
        f"acceptance_limit>={minimum_acceptance} for originals alone",
        minimum_acceptance,
    )
    total = BudgetTracker(BudgetConfig(max_target_calls=cap))
    total.reserve_targets(reserved)
    _require(
        total,
        f"session_limit>={minimum_training + reserved} ({minimum_training} training + {reserved} reserved)",
        minimum_training,
    )
    if reserved < maximum_acceptance:
        warnings.append("acceptance depends on frozen body deduplication")
    if cap - reserved < len(arms) * sum(per_lane.values()):
        warnings.append("training capacity below aggregate lane caps")
    if any(
        row["ordinary_steps"] > (row["epochs"] or plan["rounds"])
        for group in lanes.values()
        for row in group.values()
    ):
        warnings.append(
            "multi-batch training may change parents before all seed answers are shared"
        )
    reference_training -= shared_seed + shared_prefix
    reference_acceptance = maximum_acceptance - reference_aliases * held
    if reference_training > cap - reserved:
        warnings.append("reference exceeds available training capacity")
    return {
        "lanes": lanes,
        "limits": {
            "per_lane": per_lane,
            "sessions_including_retries": cap,
            "training_after_reserve": cap - reserved,
        },
        "minimum": {
            "assumption": "Lower bound only. Maximum sharing, cache hits and no intervention need not be attainable together.",
            "target": minimum_target,
            "optimizer": minimum_edits,
            "training": minimum_training,
            "total": minimum_training + minimum_acceptance,
            "including_reserve": minimum_training + reserved,
        },
        "acceptance": {
            "minimum": minimum_acceptance,
            "maximum": maximum_acceptance,
            "reserved": reserved,
        },
        "reference": {
            "scenario": (
                "No retries, shared identical original requests, new admitted drafts and validation panels, "
                "balanced analyst batches and one merge when needed, no ranking. "
                "Single-batch SkillOpt pairs fork at second reflection."
            ),
            "shared_seed": shared_seed,
            "shared_beyond_seed": shared_prefix,
            "training": reference_training,
            "acceptance": reference_acceptance,
            "total": reference_training + reference_acceptance,
        },
        "warnings": warnings,
    }
