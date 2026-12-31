"""Read-only execution evidence. Tool failures, business state and delivery are distinct."""

import itertools
from collections import Counter
from typing import Annotated, Literal

from pydantic import Field

from .harness import ratio
from .skill_bundle import Strict

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Count = Annotated[int, Field(ge=0)]


class Inventory(Strict):
    version: Literal[1]
    complete: bool
    input_preserved: bool
    input_sha256: Hash | None
    result_present: bool
    result_sha256: Hash | None
    skill_present: bool
    skills_dir: bool
    git_sha256: Hash | None
    extra_files: Count
    extra_dirs: Count
    symlinks: Count
    special_files: Count

    def extras(self):
        return self.extra_files + self.extra_dirs + self.symlinks + self.special_files


def workspace_diff(info, input_sha, available):
    before = Inventory.model_validate(info["initial"])
    after = Inventory.model_validate(info["workspace"])
    if not (
        before.complete
        and before.input_preserved
        and before.input_sha256 == input_sha
        and not before.result_present
        and before.result_sha256 is None
        and before.skill_present is available
        and before.skills_dir
        and before.git_sha256
        and not before.extras()
    ):
        raise ValueError("unclean initial workspace")
    if not after.complete or (after.input_preserved and after.input_sha256 != input_sha):
        raise ValueError("incomplete or inconsistent workspace inventory")
    if after.result_sha256 != info["file_sha256"] or after.result_present != bool(
        after.result_sha256
    ):
        raise ValueError("unverified result file")
    changes = {
        "input_changed": not after.input_preserved,
        "skills_dir_removed": not after.skills_dir,
        "skill_changed": before.skill_present != after.skill_present,
        "git_changed": before.git_sha256 != after.git_sha256,
        **{
            k: getattr(after, k) for k in ("extra_files", "extra_dirs", "symlinks", "special_files")
        },
    }
    return {**changes, "unexpected_change": any(changes.values()), "reset_verified": True}


def trajectory(passes):
    """Only count a correction that survives the final delivered version."""
    if not passes:
        return "no_file"
    if all(passes):
        return "clean"
    if passes[-1]:
        return "restored" if passes[0] else "recovered"
    if not any(passes):
        return "unresolved"
    return "relapsed" if any(not a and b for a, b in itertools.pairwise(passes)) else "regressed"


def revisions(scores, protected):
    """Every scored write has an independent read digest or the verifier's final digest."""
    records = []
    for i, grade in enumerate(scores):
        fixed, lost = scores[i - 1].changes_to(grade) if i else ([], [])
        records.append(
            {
                "passed": grade.passed,
                "fields": grade.fields,
                "extra": grade.extra,
                "fixed": fixed,
                "lost": lost,
                "protected_errors": sorted(set(protected) - grade.correct),
            }
        )
    errors = set().union(*(r["protected_errors"] for r in records))
    pending = set(records[-1]["protected_errors"]) if scores else set()
    return {
        "writes": records,
        "status": trajectory([g.passed for g in scores]),
        "protected": {
            "assessed": bool(scores and protected),
            "violated": sorted(errors),
            "restored": sorted(errors - pending),
            "remaining": sorted(pending),
        },
    }


def summarize(rows):
    """Denominators are trial counts. No incident means recovery is unmeasured."""
    statuses = Counter(r["status"] for r in rows)
    initial_errors = sum(bool(r["writes"]) and not r["writes"][0]["passed"] for r in rows)
    incidents = [r["protected"] for r in rows if r["protected"]["violated"]]
    restored = sum(not v["remaining"] for v in incidents)
    opportunities = sum(r["execution"]["recovery_opportunities"] for r in rows)
    retries = sum(r["execution"]["recovered"] for r in rows)
    return {
        "trials": len(rows),
        "expected_skill": sum(r["positive"] for r in rows),
        "official_passes": sum(r["reward"]["overall"] == 1 for r in rows),
        "reset_verified": sum(r["workspace"]["reset_verified"] for r in rows),
        "workspace_changes": sum(r["workspace"]["unexpected_change"] for r in rows),
        "write_outcomes": dict(statuses),
        "initially_wrong": initial_errors,
        "correction_rate": ratio(statuses["recovered"], initial_errors),
        "protected_checked": sum(r["protected"]["assessed"] for r in rows),
        "protected_incidents": len(incidents),
        "protected_restored": restored,
        "protected_unresolved": len(incidents) - restored,
        "protected_recovery_rate": ratio(restored, len(incidents)),
        "tool_failures": sum(r["execution"]["failed_actions"] for r in rows),
        "tool_recovery_opportunities": opportunities,
        "tool_recovered": retries,
        "tool_recovery_rate": ratio(retries, opportunities),
        "reply_vs_file": dict(Counter(r["delivery"]["status"] for r in rows)),
    }
