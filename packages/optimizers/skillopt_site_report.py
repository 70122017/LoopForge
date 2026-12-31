"""Read-only projection of the website's SkillOpt events and one-shot acceptance."""

from dataclasses import replace

from packages.evaluation import iteration_report
from packages.evaluation.comparison import TrialKey, fingerprint


def locked_panel(
    run_id, grader, cases, executions, scored, checks, candidate_id, version, *, header_length=0
):
    """Reuse the gate's exact grades and protected subchecks, including format and nested JSON."""
    body = fingerprint(version.content[header_length:])
    panel = {}
    grader_sha = fingerprint(grader.model_dump())
    for case, execution, score in zip(cases, executions, scored, strict=True):
        row = score.accuracy_observation
        if row is None or row.status != "scored" or type(row.passed) is not bool:
            return None
        key = TrialKey(str(run_id), "locked_test", str(case.id), 1, str(candidate_id))
        if (
            execution.run_id != run_id
            or execution.artifact_version_id != version.id
            or execution.test_case_id != case.id
            or execution.id != score.execution_id
            or row.key != key
            or row.contract != fingerprint([run_id, score.execution_id, case.id, candidate_id])
            or row.grader_sha != grader_sha
            or row.answer_sha != fingerprint(case.expected_answer)
            or row.passed != score.scores["accuracy"]
            or (key.case, 1) in panel
        ):
            raise ValueError("SkillOpt 锁定验收与评分记录不匹配")
        if grader.kind in ("json", "strict_json"):
            fields = grader.passed_checks(case.expected_answer, case.expected_answer)
        elif grader.kind == "numeric":
            fields = {"#numeric"}
        else:
            fields = row.fields.keys()
        passed = checks[case.id]
        if not passed <= fields:
            raise ValueError("SkillOpt 锁定验收含未定义的保护项")
        panel[key.case, 1] = replace(
            row,
            key=replace(key, candidate=body),
            fields={name: "correct" if name in passed else "wrong_value" for name in fields},
        )
    return body, panel


def _tracks(search):
    """Document identity is the stored version, even on a validation-cache hit."""
    attempts, versions = search["attempts"], search["versions"]
    upstream = search.get("upstream", {})
    slow = {u["round"]: u for u in search["slow_updates"]}
    if len(slow) != len(search["slow_updates"]) or any(not 1 <= n <= len(attempts) for n in slow):
        raise ValueError("SkillOpt 慢更新轮次不匹配")
    best = "initial_skill"
    first = first_round = None
    tracks = []
    for index, step in enumerate(attempts):
        number = index + 1
        parent = step["parent_origin"]
        if number != step["round"] or versions[parent]["version_id"] != step["parent_version_id"]:
            raise ValueError("SkillOpt 普通步父稿来源不匹配")
        ordinary = step.get("ordinary_origin")
        if step["decision"] == "skip_no_patches":
            ordinary = parent
        elif "upstream_action" in step:
            expected = parent if step["upstream_action"] == "reject" else step["origin"]
            if ordinary != expected or versions[step["origin"]]["version_id"] != step["version_id"]:
                raise ValueError("SkillOpt 普通步保留稿来源不匹配")
        if step["decision"] == "accepted" and first is None:
            first, first_round = ordinary, number
        if step.get("upstream_action") == "accept_new_best":
            best = ordinary
        if number < len(attempts):
            working = attempts[number]["parent_origin"]
        else:
            # Final validation can promote a slow document after the last regular gate.
            working = upstream.get("current_origin")
            best = upstream.get("best_origin", best)
        update = slow.get(number)
        if working and working != (update["origin"] if update else ordinary):
            raise ValueError("SkillOpt 轮末工作稿来源不匹配")
        proposal = None if step["decision"] == "skip_no_patches" else step.get("origin")
        track = {"round": number, "decision": step["decision"]}
        if update:
            if versions[update["origin"]]["version_id"] != update["version_id"] or (
                ordinary and versions[ordinary]["version_id"] != update["parent_version_id"]
            ):
                raise ValueError("SkillOpt 慢更新版本来源不匹配")
            track["update_kind"] = (
                "placeholder" if update["decision"] == "placeholder" else "slow_update"
            )
        for label, origin in (
            ("parent", parent),
            ("proposal", proposal),
            ("ordinary", ordinary),
            ("best", best),
            ("working", working),
        ):
            version = versions[origin] if origin else {}
            track[label] = version.get("body_sha")
            track[label + "_origin"] = origin
            track[label + "_version_id"] = version.get("version_id")
        tracks.append(track)
    if first is None and upstream and best != "initial_skill":
        first, first_round = best, upstream["best"]
    return tracks, first, first_round


def site_assessment(search, locked, questions, training_cost, winner_id, recommendation):
    """Keep the official recommendation distinct from the website's final release decision."""
    versions = search["versions"]
    original = versions["initial_skill"]
    tracks, first, first_round = _tracks(search)
    upstream = search.get("upstream", {})
    final = versions[upstream["best_origin"]] if upstream else None
    if final and (
        final["version_id"] != upstream["best_version_id"]
        or tracks[-1]["working_version_id"] != upstream["current_version_id"]
    ):
        raise ValueError("SkillOpt 官方返回稿与站点冻结版本不匹配")

    panels = {}
    unavailable = None
    if not search["training_complete"]:
        unavailable = "interrupted"
    elif not search["acceptance_eligible"]:
        # An ordinary edit can improve a weaker working copy without beating the original.
        unavailable = "no_admission" if first is None else "original_retained"
    elif not locked or not locked.get("site_panels") or not all(locked["site_panels"]):
        unavailable = "incomplete_acceptance"
    elif final["body_sha"] == original["body_sha"]:
        # Two independent answers for identical text cannot measure the benefit of a change.
        unavailable = "same_body"
    else:
        seed, winner = locked["site_panels"]
        if seed[0] != original["body_sha"] or winner[0] != final["body_sha"]:
            raise ValueError("SkillOpt 验收答卷与冻结稿不匹配")
        panels = dict((seed, winner))

    assessment = iteration_report.assess_trajectory(
        panels,
        original=original["body_sha"],
        final=final["body_sha"] if final else None,
        first=versions[first]["body_sha"] if first else None,
        first_round=first_round,
        tracks=tracks,
        critical=None,
        questions=questions,
        repeats=1,
        training_cost=training_cost,
        unavailable=unavailable,
    )
    assessment["selection"].update(
        first_origin=first,
        final_origin=upstream.get("best_origin"),
        validation_winner_id=winner_id,
    )
    use_candidate = recommendation == "use_candidate"
    assessment["delivery"] = {
        "decision": recommendation,
        "candidate_id": winner_id if use_candidate else None,
        "locked_test_passed": locked["passed"] if locked else None,
        **(final if use_candidate else original),
    }
    return assessment
