"""Read-only reports on frozen text trials. Never used by search or selection."""

from collections import defaultdict

from .comparison import EvaluationResult, TrialKey, fingerprint, metrics
from .iteration import first_repairs, measure
from .iteration_tracks import track_hashes


def delivery_risk(delta):
    """Existing text delivery criteria. A reviewable candidate still needs a human decision."""
    checks = {
        "positive_net": delta["net"] > 0,
        "no_new_wrong_answers": delta["harmed"] == 0,
        "no_critical_loss": not delta["critical_losses"],
    }
    blockers = [name for name, ok in checks.items() if not ok]
    return {
        "checks": checks,
        "blockers": blockers,
        "critical_losses": delta["critical_losses"],
        "critical_fields_lost": sum(len(row["fields"]) for row in delta["critical_losses"]),
        "decision": "keep_original" if blockers else "eligible_for_review",
        "approval": "not_reviewed",
    }


def observations(grades):
    panels = defaultdict(dict)
    for grade in grades:
        key = TrialKey(**grade["key"])
        row = EvaluationResult(**{**grade, "key": key})
        panel = panels[key.candidate]
        ident = key.case, key.repeat
        if (
            key.partition != "locked_test"
            or row.status != "scored"
            or type(row.passed) is not bool
            or ident in panel
        ):
            raise ValueError("invalid or duplicate acceptance observation")
        panel[ident] = row
    return dict(panels)


def _validate(panels, snapshots, critical, questions, repeats, *, partition="locked_test"):
    required = {key for key in snapshots.values() if key is not None}
    if not required <= panels.keys() or not snapshots["original"] or not snapshots["final"]:
        raise ValueError("missing frozen candidate")
    base = panels[snapshots["original"]]
    cases = {k[0] for k in base}
    expected = {(uid, r) for uid in cases for r in range(1, repeats + 1)}
    if not expected or len(cases) != questions or len({v.key.business for v in base.values()}) != 1:
        raise ValueError("invalid acceptance population")
    if any(panels[name].keys() != expected for name in required):
        raise ValueError("unpaired acceptance trials")
    for name in required:
        for key, row in panels[name].items():
            seed = base[key[0], 1]
            if (
                type(row.key.repeat) is not int
                or row.key.partition != partition
                or row.status != "scored"
                or type(row.passed) is not bool
                or row.key.candidate != name
                or (row.key.case, row.key.repeat) != key
                or row.key.business != seed.key.business
                or not row.grader_sha
                or not row.answer_sha
                or row.answer_sha != seed.answer_sha
                or row.grader_sha != seed.grader_sha
                or row.fields.keys() != seed.fields.keys()
                or (critical is not None and not set(critical) <= row.fields.keys())
            ):
                raise ValueError("incompatible grading evidence")
    return sorted(cases)


def three_version(
    panels, original, parent, proposal, critical, *, questions, repeats, partition="locked_test"
):
    """Attribute one edit on a verified batch, independent of the selection decision.

    Keys identify unique bodies. 001 is relative to these three bodies only.
    """
    if proposal is None:
        return {"status": "no_proposal"}
    if parent == proposal:
        return {"status": "same_body"}
    roles = {"original": original, "parent": parent, "proposal": proposal}
    missing = [role for role, name in roles.items() if name not in panels]
    if missing:
        return {"status": "unmeasured", "missing": missing}
    _validate(
        panels,
        {"original": original, "parent": parent, "final": proposal},
        critical,
        questions,
        repeats,
        partition=partition,
    )
    seed, before, after = panels[original], panels[parent], panels[proposal]
    counts = {format(n, "03b"): 0 for n in range(8)}
    for key in seed:
        code = "".join("1" if panel[key].passed else "0" for panel in (seed, before, after))
        counts[code] += 1
    if critical is None:
        critical = {name for row in seed.values() for name in row.fields}
    return {
        "status": "measured",
        "counts": counts,
        "new_repairs": counts["001"],
        "restored": counts["101"],
        "lost_repairs": counts["010"],
        "new_harms": counts["110"],
        "unchanged": sum(counts[k] for k in ("000", "011", "100", "111")),
        "critical_losses": measure(before, after, critical)["critical_losses"],
    }


def assess(
    panels,
    snapshots,
    critical,
    *,
    questions,
    repeats,
    first_round,
    rounds,
    training_cost,
    partial=False,
    partition="locked_test",
):
    """Compare the same final recommendation to each observed milestone, never a rejected draft."""
    cases = _validate(panels, snapshots, critical, questions, repeats, partition=partition)
    refs = {name: panels[key] for name, key in snapshots.items() if key is not None}
    seed, final = refs["original"], refs["final"]
    if critical is None:
        critical = {k for row in seed.values() for k in row.fields}
    if (not partial and ("first" in refs) != (first_round is not None)) or (
        first_round is not None and not 1 <= first_round <= rounds
    ):
        raise ValueError("inconsistent first admission")
    deltas = {
        name: measure(refs[name], final, critical) if name in refs else None
        for name in ("original", "first", "second")
    }
    base = deltas["original"]
    first = refs.get("first")
    # A cached observation cannot establish whether a later revision preserved a fix.
    later = first is not None and first_round < rounds and snapshots["first"] != snapshots["final"]
    if first_round is None and snapshots["original"] != snapshots["final"]:
        raise ValueError("changed final body without admission")
    repairs = first_repairs(seed, first, final) if later else None
    if repairs is not None:
        repairs["retained"] = repairs["fixed"] - repairs["relapsed"]
        repairs["retention_rate"] = (
            repairs["retained"] / repairs["fixed"] if repairs["fixed"] else None
        )
    # A missing intermediate snapshot cannot document a transient error.
    intermediate = {
        n: label for n, label in ((2, "second"), (3, "third")) if label in refs and n < rounds
    }
    trials = []
    for key in sorted(seed):
        passed = {name: data[key].passed for name, data in refs.items()}
        repaired = first is not None and not seed[key].passed and first[key].passed
        recovered = (
            repaired
            and final[key].passed
            and any(n > first_round and not passed[label] for n, label in intermediate.items())
        )
        gained, lost = seed[key].changes_to(final[key])
        trials.append(
            {
                "case": key[0],
                "repeat": key[1],
                "passed": passed,
                "net": int(final[key].passed) - int(seed[key].passed),
                "after_second": int(final[key].passed) - int(passed["second"])
                if "second" in passed
                else None,
                "lost_since_first": sorted(first[key].correct - final[key].correct)
                if first
                else None,
                "first_repair": repaired if first is not None else None,
                "relapsed": not final[key].passed if repaired and later else None,
                "recovered_after_relapse": recovered,
                "recovered_after_harm": seed[key].passed
                and final[key].passed
                and any(
                    not passed[label] for label in ("first", "second", "third") if label in passed
                ),
                "gained_fields": gained,
                "lost_fields": lost,
                "critical_losses": sorted(set(lost).intersection(critical)),
                "final_answer_micro_cny": final[key].usage.get("micro_cny"),
            }
        )
    stable, variable = {}, {}
    for label, rows in refs.items():
        hits = {uid: sum(rows[uid, i].passed for i in range(1, repeats + 1)) for uid in cases}
        stable[label] = sum(n == repeats for n in hits.values())
        variable[label] = [uid for uid, n in hits.items() if 0 < n < repeats]
    return {
        "selection": {
            "snapshots": snapshots,
            "first_round": first_round,
            "rounds": rounds,
            "outcome": "no_admission"
            if first_round is None
            else "original_body"
            if snapshots["final"] == snapshots["original"]
            else "changed_body",
        },
        "research": {
            "questions": questions,
            "repeats": repeats,
            "passed": {name: metrics(data.values())["passed"] for name, data in refs.items()},
            "all_repeats_correct": stable,
            "variable_cases": variable,
            "final_minus": deltas,
            "first_repairs": repairs,
            "observed_intermediate_rounds": sorted(intermediate),
            "first_to_final_comparable": later,
            "recovered_after_relapse": sum(t["recovered_after_relapse"] for t in trials),
            "recovered_after_harm": sum(t["recovered_after_harm"] for t in trials),
            "after_second": deltas["second"]["net"] if deltas["second"] else None,
            "changed_after_second": snapshots["second"] != snapshots["final"]
            if "second" in refs
            else None,
            "direction": "improved"
            if base["net"] > 0
            else "declined"
            if base["net"] < 0
            else "tied",
            "training_cost": training_cost,
            "trials": trials,
        },
        **({"delivery_risk": delivery_risk(base)} if partition == "locked_test" else {}),
    }


def _ids(keys):
    # JSON receipts must compare identically before and after a round trip.
    return [list(k) for k in sorted(keys)]


def paired_delta(panels, before, after, critical):
    """Both endpoints must have independent-test evidence. Same text reuses one panel."""
    if before not in panels or after not in panels:
        return None
    left, right = panels[before], panels[after]
    delta = measure(left, right, critical)
    return {
        **delta,
        "fixed_ids": _ids(k for k in left if not left[k].passed and right[k].passed),
        "harmed_ids": _ids(k for k in left if left[k].passed and not right[k].passed),
        "unchanged_body": before == after,
    }


def _arm_outcome(run, score, panels, critical):
    """Training costs only. Held-out calls are counted once per distinct body elsewhere."""
    meter = run.get("meter", {})
    attempts = meter.get("attempts")
    inclusive = attempts + meter["shared_reuses"] if attempts is not None else None
    stable = score["all_repeats_correct"]
    net = stable["final"] - stable["original"]
    base = score["vs_final"]["original"]

    # Repeated answers do not increase the number of independent questions.
    # A recipient of shared calls has no standalone estimate from its own charges alone.
    def per_gain(calls):
        return calls / net if calls and net > 0 and base["net"] > 0 else None

    ids = score["snapshots"]
    original, final = panels[ids["original"]], panels[ids["final"]]
    return {
        "definition": run["arm"],
        "paired_trials": len(original),
        "accuracy": {
            k: v["passed"] / v["valid"] if v else None for k, v in score["scores"].items()
        },
        "critical_fields_fixed": sum(
            len((final[k].correct - row.correct).intersection(critical))
            for k, row in original.items()
        ),
        "critical_fields_lost": sum(len(v["fields"]) for v in base["critical_losses"]),
        "stable_net_questions": net,
        "cost_scope": "training",
        "logical_calls": run["calls"],
        "attempts": attempts,
        "attempts_including_shared": inclusive,
        "attempts_per_net_correct_question": per_gain(attempts),
        "inclusive_attempts_per_net_correct_question": per_gain(inclusive),
    }


def validate_arms(runs, target=None):
    if not any("arm" in run for run in runs.values()):
        return
    for name, run in runs.items():
        arm = run.get("arm")
        if (
            not isinstance(arm, dict)
            or arm.get("id") != name
            or arm.get("engine") != run["engine"]
            or (target is not None and arm.get("target") != target)
            or type(arm.get("progress_feedback")) is not bool
        ):
            raise ValueError("mismatched experiment arm")


def _retention(fixed, panel):
    lost = [key for key in fixed if not panel[tuple(key)].passed]
    kept = len(fixed) - len(lost)
    return {
        "fixed": fixed,
        "lost": lost,
        "total": len(fixed),
        "kept": kept,
        "rate": kept / len(fixed) if fixed else None,
    }


def comparison_fields(runs, scores, panels, critical):
    """Pair frozen endpoints by actual engine and treatment, independent of labels or order."""

    def unique(engine, feedback=None):
        matches = [
            name
            for name, run in runs.items()
            if run["engine"] == engine
            and (feedback is None or run["arm"]["progress_feedback"] is feedback)
        ]
        return matches[0] if len(matches) == 1 else None

    ends = {key: s["snapshots"]["final"] for key, s in scores.items()}
    direct = unique("direct")
    fields = {
        "vs_direct": {
            name: measure(panels[ends[direct]], panels[sha], critical)
            for name, sha in ends.items()
            if name != direct
        }
        if direct is not None
        else None
    }
    if not any("arm" in run for run in runs.values()):
        return fields
    validate_arms(runs)
    off, on = unique("skillopt", False), unique("skillopt", True)
    prefix = None
    if off and on:
        for before, after in ((off, on), (on, off)):
            evidence = runs[after].get("meter", {}).get("prefix")
            if evidence and evidence["source"] == before:
                prefix = evidence["observed"]

    def pair(a, b):
        if a is None or b is None:
            return None
        return {
            "before": a,
            "after": b,
            "different_feedback": runs[a]["arm"]["progress_feedback"]
            != runs[b]["arm"]["progress_feedback"],
            **paired_delta(panels, ends[a], ends[b], critical),
        }

    # Compare retention on the same observed repairs, never on two unrelated denominators.
    common = None
    if on and off and all(scores[k]["first_repairs"] is not None for k in (off, on)):
        old = panels[scores[on]["snapshots"]["original"]]
        fixed = _ids(
            key
            for key, row in old.items()
            if not row.passed
            and all(panels[scores[k]["snapshots"]["first"]][key].passed for k in (off, on))
        )
        common = {k: _retention(fixed, panels[ends[k]]) for k in (off, on)}
    feedback = pair(off, on)
    if feedback:
        feedback["common_first_repairs"] = common
    fields["comparisons"] = {
        "arms": {k: _arm_outcome(r, scores[k], panels, critical) for k, r in runs.items()},
        "on_vs_direct": pair(direct, on),
        "off_vs_direct": pair(direct, off),
        "on_vs_off": feedback,
        "feedback_intervention": prefix,
    }
    return fields


def _curve(panels, sequence, critical):
    # Positions are actual round numbers, including the seed at zero. Never bridge a gap.
    def edge(i, j):
        return paired_delta(panels, sequence[i], sequence[j], critical)

    changes = [edge(i - 1, i) for i in range(1, len(sequence))]
    late = changes[2:]
    second = edge(2, -1) if late else None
    retention = None
    if second and not second["unchanged_body"]:
        retention = _retention(edge(0, 2)["fixed_ids"], panels[sequence[-1]])
    complete = bool(changes) and all(changes)
    relapsed = recovered = restored = None
    if complete:
        seed = {k for k, v in panels[sequence[0]].items() if v.passed}
        repaired, lost, harmed = set(), set(), set()
        for change in changes:
            gained, dropped = (set(map(tuple, change[k])) for k in ("fixed_ids", "harmed_ids"))
            repaired.update(gained - seed)
            lost.update(dropped & repaired)
            harmed.update(dropped & seed)
        end = {k for k, v in panels[sequence[-1]].items() if v.passed}
        relapsed, recovered, restored = _ids(lost), _ids(lost & end), _ids(harmed & end)
    return {
        "steps": changes,
        "final_vs_original": edge(0, -1) if changes else None,
        "second_to_final": second,
        "second_retention": retention,
        "after_second": second["net"] if second else None,
        "continuous": all(d["net"] > 0 for d in late) if len(late) >= 2 and all(late) else None,
        "relapsed_ids": relapsed,
        "recovered_after_relapse": recovered,
        "recovered_after_harm": restored,
    }


def assess_trajectory(
    panels,
    *,
    original,
    final,
    first,
    first_round,
    tracks,
    critical,
    questions,
    repeats,
    training_cost,
    unavailable=None,
    snapshots=None,
    partition="locked_test",
):
    """Compare frozen bodies within one partition. Only locked tests inform delivery."""
    rounds = len(tracks)
    if [t["round"] for t in tracks] != list(range(1, rounds + 1)):
        raise ValueError("inconsistent round sequence")
    if rounds and final is not None and tracks[-1]["best"] not in (None, final):
        raise ValueError("final recommendation mismatch")
    if (first is None) != (first_round is None) or (
        first_round is not None and not 1 <= first_round <= rounds
    ):
        raise ValueError("inconsistent first admission")
    if unavailable and panels:
        raise ValueError("unavailable assessment cannot contain trials")
    roles = ("best", "working", "ordinary")
    missing = [f"{role}_{t['round']}" for t in tracks for role in roles if t[role] not in panels]
    if first and first not in panels:
        missing.append("first")
    if snapshots is not None and any(v is not None and v not in panels for v in snapshots.values()):
        raise ValueError("missing frozen candidate")
    if snapshots is None:
        snapshots = {
            "original": original,
            "first": first,
            "second": tracks[1]["best"] if rounds > 2 else None,
            "third": tracks[2]["best"] if rounds > 3 else None,
            "final": final,
        }
    if critical is None:
        # Site graders define protected fields per question. Pairwise schemas must still agree.
        protected = {k for row in panels.get(original, {}).values() for k in row.fields}
    else:
        protected = set(critical)
    measured = original in panels and final in panels
    if panels and not measured:
        raise ValueError("missing paired endpoints")
    if measured:
        observed = {k: v if v in panels else None for k, v in snapshots.items()}
        observed.update(
            {f"{role}_{t['round']}": t[role] for t in tracks for role in roles if t[role] in panels}
        )
        report = assess(
            panels,
            observed,
            critical,
            questions=questions,
            repeats=repeats,
            first_round=first_round,
            rounds=rounds,
            training_cost=training_cost,
            partial=True,
            partition=partition,
        )
        if repeats < 2:
            report["research"].update(all_repeats_correct=None, variable_cases=None)
    else:
        unavailable = unavailable or "incomplete_acceptance"
        report = {
            "selection": {"outcome": unavailable, "rounds": rounds, "first_round": first_round},
            "research": {
                "questions": questions,
                "repeats": repeats,
                "passed": {},
                "all_repeats_correct": None,
                "variable_cases": None,
                "final_minus": dict.fromkeys(("original", "first", "second")),
                "first_repairs": None,
                "after_second": None,
                "direction": None,
                "training_cost": training_cost,
                "trials": [],
            },
            "delivery_risk": {
                "checks": None,
                "blockers": [unavailable],
                "critical_losses": None,
                "critical_fields_lost": None,
                "decision": "keep_original",
                "approval": "not_reviewed",
            },
        }
    if partition != "locked_test":
        report.pop("delivery_risk", None)
    report["selection"]["snapshots"] = snapshots
    missing_reason = "missing_intermediate" if missing else "single_pass" if repeats < 2 else None
    report["coverage"] = {
        "status": "unmeasured" if not measured else "partial" if missing_reason else "measured",
        "reason": unavailable or missing_reason,
        "questions": questions,
        "repeats": repeats,
        "paired_trials": questions * repeats if measured else None,
        "stability_measured": measured and repeats >= 2,
        "missing": missing,
    }
    counts = {sha: sum(x.passed for x in rows.values()) for sha, rows in panels.items()}
    report["trajectory"] = {
        "rounds": [
            {
                **t,
                **{role + "_score": counts.get(t[role]) for role in roles},
                "slow_update": paired_delta(panels, t["ordinary"], t["working"], protected)
                if t.get("update_kind") == "slow_update"
                else None,
            }
            for t in tracks
        ],
        **{
            role: _curve(panels, [original, *(t[role] for t in tracks)], protected)
            for role in ("best", "working")
        },
    }
    for step in report["trajectory"]["rounds"]:
        if "proposal" not in step:  # Older reports only recorded retained versions.
            continue
        step["attribution"] = three_version(
            panels,
            original,
            step["parent"],
            step["proposal"],
            critical,
            questions=questions,
            repeats=repeats,
            partition=partition,
        )
        step["slow_attribution"] = (
            three_version(
                panels,
                original,
                step["ordinary"],
                step["working"],
                critical,
                questions=questions,
                repeats=repeats,
                partition=partition,
            )
            if step.get("update_kind") == "slow_update"
            else None
        )
    if measured:
        # Report transient losses on the best track only when all adjacent steps are observed.
        best = report["trajectory"]["best"]
        for label in ("recovered_after_relapse", "recovered_after_harm"):
            events = best[label]
            report["research"][label] = len(events) if events is not None else None
            for trial in report["research"]["trials"]:
                trial[label] = (
                    [trial["case"], trial["repeat"]] in events if events is not None else None
                )
    return report


def assess_runs(
    runs,
    result,
    critical,
    *,
    panels=None,
    shared=None,
    owner=None,
    legacy=False,
    include_attribution=True,
):
    """Published grades must still correspond to the frozen recommendation and paired scores."""
    if panels is None:
        panels = observations(t["grade"] for t in result["trials"])
    if set(runs) != set(result["scores"]) or not runs:
        raise ValueError("missing training arm")
    reports = {}
    used = set()
    for name, run in runs.items():
        scores = result["scores"][name]
        indices = run["milestones"]
        ids = {
            k: fingerprint(run["versions"][str(v)]) if v is not None else None
            for k, v in indices.items()
        }
        used.update(k for k in ids.values() if k)
        if ids != scores["snapshots"] or ids["final"] != scores["recommended"]:
            raise ValueError("frozen candidate mismatch")
        if shared is not None:
            # The four-arm study charges the shared prefix to prompt-direct once.
            # Compare each lane as if it also paid for that prefix.
            charged = run["meter"]
            inclusive = {k: v + (0 if name == owner else shared[k]) for k, v in charged.items()}
            cost = {"charged": charged, "including_shared": inclusive}
        elif "meter" in run:
            cost = run["meter"]
        else:
            cost = {"simulated_calls": run["calls"], "micro_cny": 0}
        params = {
            "questions": result["questions"],
            "repeats": result["repeats"],
            "first_round": run.get("first_round", indices["first"]),
            "training_cost": cost,
        }
        if legacy:
            report = assess(panels, ids, critical, rounds=len(run["steps"]), **params)
        else:
            report = assess_trajectory(
                panels,
                snapshots=ids,
                original=ids["original"],
                first=ids["first"],
                final=ids["final"],
                tracks=track_hashes(run, include_sources=True, include_edits=include_attribution),
                critical=critical,
                **params,
            )
            report["delivery"] = {
                "decision": scores["decision"],
                "body_sha": scores["delivery"],
                "approval": scores["approval"],
            }
        research = report["research"]
        if "arm" in run:
            repairs = research["first_repairs"]
            expected = (
                {k: repairs[k] for k in ("fixed", "relapsed", "relapse_rate")} if repairs else None
            )
            if scores["first_repairs"] != expected:
                raise ValueError("first repairs disagree with paired receipts")
        hits = research["all_repeats_correct"] or research["passed"]
        if (
            any(
                (metrics(panels[v].values()) if v else None) != scores["scores"].get(k)
                for k, v in ids.items()
            )
            or {
                k: measure(panels[v], panels[ids["final"]], critical) if v else None
                for k, v in ids.items()
                if k != "final"
            }
            != scores["vs_final"]
            or {k: hits.get(k) if v else None for k, v in ids.items()}
            != scores["all_repeats_correct"]
            or scores["delivery"]
            != (ids["original"] if scores["decision"] == "keep_original" else None)
            or scores["approval"] != "not_reviewed"
            or report["research"]["after_second"] != scores["after_second"]
            or report["delivery_risk"]["decision"] != scores["decision"]
        ):
            raise ValueError("acceptance results disagree with receipts")
        reports[name] = report
    if used != panels.keys():
        raise ValueError("unexpected acceptance candidate")
    if "comparisons" in result or any("arm" in r for r in runs.values()):
        expected = comparison_fields(runs, result["scores"], panels, critical)
        if {k: result.get(k) for k in ("vs_direct", "comparisons")} != expected:
            raise ValueError("arm comparison does not match paired receipts")
    return reports
