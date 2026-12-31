"""Recover version identities from training receipts before deduplicating by text."""

from .comparison import fingerprint

_ROLES = ("ordinary", "best", "working")


def _check_steps(run):
    versions = run["versions"]
    if (
        not run["steps"]
        or "0" not in versions
        or any(not isinstance(body, str) or not body.strip() for body in versions.values())
    ):
        raise ValueError("missing iteration steps or seed")
    used = {"0"}
    for i, step in enumerate(run["steps"], 1):
        if type(step["round"]) is not int or step["round"] != i:
            raise ValueError("invalid iteration round")
        proposal = step["proposal"]
        if proposal is not None:
            if type(proposal) is not int or proposal != i:
                raise ValueError("invalid proposal round")
            used.add(str(i))
        for field, digest in (
            ("proposal", "body_sha"),
            ("parent", "parent_sha"),
            ("retained", "retained_sha"),
        ):
            key = step[field]
            if key is None and field == "proposal" and step[digest] is None:
                continue
            if type(key) not in (int, str) or fingerprint(versions[str(key)]) != step[digest]:
                raise ValueError(f"invalid {field} version in round {i}")
    return used


def _official(run, used):
    """Follow the trainer's event order. Slow documents have no ordinary gate."""
    native, steps, versions = run["native"], run["steps"], run["versions"]
    epochs = native["trace"]["epochs"]
    count = native["recipe"]["steps_per_epoch"]
    if (
        type(count) is not int
        or count < 1
        or native["steps"] != len(steps)
        or len(epochs) != native["recipe"]["num_epochs"]
        or len(steps) != count * len(epochs)
    ):
        raise ValueError("incomplete SkillOpt epochs")
    events = iter(run["events"])

    def next_event(kind):
        for record in events:
            detail = record["detail"]
            if record["event"] != detail["event"] or record["sha"] != fingerprint(detail):
                raise ValueError("invalid SkillOpt event digest")
            if detail["event"] == "history":
                if not 0 < detail["step"] < record["step"] <= len(steps):
                    raise ValueError("invalid SkillOpt history round")
                continue
            if (
                detail["event"] != kind
                or record["step"] != i
                or detail["step"] != i
                or detail["epoch"] != epoch
                or detail["parent_origin"] != current
                or (kind != "edits" and detail["parent"] != versions[str(origins[current])])
            ):
                raise ValueError(f"invalid SkillOpt {kind} lineage in round {i}")
            return detail
        if kind:
            raise ValueError(f"missing SkillOpt {kind} event")

    current = "initial_skill"
    origins = {current: 0}
    incumbent = 0
    incumbent_score = None
    rows = []
    for i, step in enumerate(steps, 1):
        epoch = (i - 1) // count + 1
        stats = epochs[epoch - 1]
        if stats["epoch"] != epoch or stats["steps"] != list(
            range((epoch - 1) * count + 1, epoch * count + 1)
        ):
            raise ValueError("invalid SkillOpt epoch steps")
        if step["parent"] != origins[current]:
            raise ValueError(f"wrong SkillOpt working parent in round {i}")
        origin = f"step_{i:04d}"
        if step["proposal"] is not None:
            edit = next_event("edits")
            if (
                edit["origin"] != origin
                or edit["current_origin"] != current
                or edit["content"] != versions[str(i)]
            ):
                raise ValueError(f"invalid SkillOpt edit in round {i}")
        action = step["decision"]
        if action != "skip":
            gate = next_event("gate")
            if (
                step["proposal"] is None
                or action not in {"accept", "accept_new_best", "reject"}
                or gate["action"] != action
                or gate["origin"] != origin
                or gate["content"] != versions[str(i)]
            ):
                raise ValueError(f"invalid SkillOpt gate in round {i}")
            origins[origin] = i
            if action != "reject":
                current = origin
            if action == "accept_new_best":
                incumbent = i
                incumbent_score = gate["score"]
            if gate["current_origin"] != current:
                raise ValueError("invalid SkillOpt gate origin")
        ordinary = origins[current]
        if step["retained"] != ordinary or step["incumbent"] != incumbent:
            raise ValueError("SkillOpt gate and recorded versions disagree")

        if i == stats["steps"][-1] and stats["slow_action"] != "no_content":
            slow = next_event("slow_document")
            if epoch == 1:
                kind, action = "placeholder", "inject_placeholder"
                name = "slow_update_placeholder_epoch_01"
            else:
                kind, action = "proposal", "force_accept"
                name = f"slow_update_epoch_{epoch:02d}"
            if (
                stats["slow_action"] != action
                or slow["kind"] != kind
                or slow["origin"] != name
                or slow["current_origin"] != name
                or slow["content"] != versions[name]
            ):
                raise ValueError("invalid SkillOpt slow document")
            current = origins[name] = name
            used.add(name)
        rows.append(
            {"round": i, "ordinary": ordinary, "best": incumbent, "working": origins[current]}
        )

    next_event(None)  # Only trailing history annotations may remain.
    if native["origins"] != origins or native["current_origin"] != current:
        raise ValueError("SkillOpt origin map or current version mismatch")
    # The trainer can promote the last working document after the last gate.
    # Its best_step is the promotion step, not necessarily the document's birth.
    final = origins[native["best_origin"]]
    if final != incumbent:
        if incumbent_score is None:
            baseline = run["batches"][0]
            if baseline["partition"] != "validation" or not baseline["trials"]:
                raise ValueError("missing initial SkillOpt validation")
            incumbent_score = sum(t["passed"] for t in baseline["trials"]) / len(baseline["trials"])
        trace = native["trace"]
        if (
            native["best_origin"] != current
            or native["best"] != len(steps)
            or versions[str(final)] == versions[str(incumbent)]
            or trace["final_selection_hard"] != trace["best_selection_hard"]
            or not trace["final_selection_hard"] > incumbent_score
        ):
            raise ValueError("invalid SkillOpt final promotion")
    elif native["best"] != incumbent:
        raise ValueError("SkillOpt best step mismatch")
    rows[-1]["best"] = final
    return rows


def _ordinary(run):
    """Direct rewriting and historical SkillOpt have no slow updates."""
    rows = []
    current = best = 0
    for step in run["steps"]:
        i, action = step["round"], step["decision"]
        if (
            "incumbent" in step
            or step["parent"] != current
            or action
            not in {
                "accept_new_best",
                "accept",
                "reject",
                "skip",
            }
        ):
            raise ValueError("invalid ordinary lineage")
        if action == "accept_new_best":
            best = current = i
        elif action == "accept" and run["engine"] == "skillopt":
            current = i
        if step["retained"] != current or (current == i and step["proposal"] is None):
            raise ValueError("invalid ordinary retained version")
        rows.append({"round": i, "ordinary": current, "best": best, "working": current})
    if run["native"].get("best", best) != best:
        raise ValueError("invalid legacy SkillOpt best version")
    return rows


def _gepa(run):
    """GEPA can branch. Its next parent is evidence of use, not of winning."""
    native, steps = run["native"], run["steps"]
    rows, pool = [], [0]
    for i, step in enumerate(steps, 1):
        if step["parent"] not in pool:
            raise ValueError("GEPA parent missing from pool")
        idx = step.get("pool_index")
        if idx is not None:
            if idx != len(pool) or step["proposal"] is None:
                raise ValueError("invalid GEPA pool addition")
            pool.append(i)
        if step["retained"] not in pool:
            raise ValueError("unknown GEPA retained version")
        rows.append(
            {
                "round": i,
                "ordinary": step["retained"],
                "best": step["retained"] if "pool" in native else None,
                "working": steps[i]["parent"] if i < len(steps) else None,
            }
        )
    if "pool" in native:
        idx = native["best_idx"]
        if pool != native["pool"] or type(idx) is not int or not 0 <= idx < len(pool):
            raise ValueError("invalid GEPA final pool")
        rows[-1]["best"] = pool[idx]
    return rows


def _aliases(rows):
    return {f"{role}_{row['round']}": row[role] for row in rows for role in _ROLES}


def _check_snapshots(run, rows):
    """Check persisted IDs even when alternative versions have identical text."""
    stamps, steps = run["milestones"], run["steps"]
    if "round_versions" in run and fingerprint(run["round_versions"]) != fingerprint(rows):
        raise ValueError("stored round versions disagree with training")
    aliases = {k: v for k, v in stamps.items() if k.startswith(("best_", "ordinary_", "working_"))}
    if aliases and fingerprint(aliases) != fingerprint(_aliases(rows)):
        raise ValueError("inconsistent or incomplete round aliases")
    first = next(
        (
            s["round"]
            for s in steps
            if s["retained"] == s["round"] or s.get("pool_index") is not None
        ),
        None,
    )
    first_round = first
    final = rows[-1]["best"]
    if first is None and run["native"].get("profile") == "official_defaults" and final != 0:
        # A previously unselected working version may win only at final validation.
        first, first_round = final, len(steps)
    if (
        stamps["original"] != 0
        or stamps["first"] != first
        or run.get("first_round", first) != first_round
    ):
        raise ValueError("invalid original or first selection")
    for idx, name in ((1, "second"), (2, "third")):
        if name in stamps:
            step = steps[idx]
            if stamps[name] != step.get("incumbent", step["retained"]):
                raise ValueError(f"invalid historical {name} snapshot")
    if final is not None and stamps["final"] != final:
        raise ValueError("invalid final recommendation")


def track_versions(run) -> list[dict]:
    """Return per-step document IDs without modifying the source receipt."""
    try:
        used = _check_steps(run)
        if run["native"].get("profile") == "official_defaults":
            if run["engine"] != "skillopt":
                raise ValueError("unexpected SkillOpt profile")
            rows = _official(run, used)
        elif run["engine"] in {"direct", "skillopt"}:
            rows = _ordinary(run)
        elif run["engine"] == "gepa":
            rows = _gepa(run)
        else:
            raise ValueError("unknown iteration engine")
        if used != set(run["versions"]):
            raise ValueError("unattributed iteration version")
        _check_snapshots(run, rows)
        return rows
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("incomplete iteration version evidence") from exc


def track_hashes(run, *, include_sources=False, include_edits=False) -> list[dict]:
    """Use the same content key as the answer ledger, never an ordinal as a hash."""
    rows = track_versions(run)
    for row, step in zip(rows, run["steps"], strict=True):
        if include_edits:
            row.update(
                parent=step["parent_sha"],
                parent_version_id=step["parent"],
                proposal=step["body_sha"],
                proposal_version_id=step["proposal"],
                decision=step["decision"],
            )
        for role in _ROLES:
            if include_sources:
                row[role + "_version_id"] = row[role]
            if row[role] is not None:
                row[role] = fingerprint(run["versions"][str(row[role])])
    if include_sources and run["native"].get("profile") == "official_defaults":
        for epoch in run["native"]["trace"]["epochs"]:
            if epoch["slow_action"] != "no_content":
                rows[epoch["steps"][-1] - 1]["update_kind"] = (
                    "placeholder" if epoch["epoch"] == 1 else "slow_update"
                )
    return rows


def tracked_milestones(run) -> dict:
    return _aliases(track_versions(run))
