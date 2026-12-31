"""Parent-side ID checks, aligned development observations and gate-independent diagnostics."""

from __future__ import annotations

from packages.optimizers.skillopt_fields import _checks
from packages.optimizers.skillopt_review import Batch


def project(cases, *sources):
    """Select aligned rows by DB case ID, including cached rows from the SAME version."""
    rows = {}
    for source in sources:
        if source is None:
            continue
        for score, row, result in zip(source.scores, source.rows, source.results, strict=True):
            key = score.test_case_id
            if key in rows or row.id != score.execution_id:
                raise ValueError("SkillOpt 开发题重复或执行记录不一致")
            rows[key] = (score, row, source.checks[key], result)
    return Batch(
        [rows[c.id][0] for c in cases],
        [rows[c.id][1] for c in cases],
        {c.id: rows[c.id][2] for c in cases},
        [rows[c.id][3] for c in cases],
    )


def gained(before, after, fields):
    """Track whole outcomes and checks separately. No implicit credit for unobserved cases."""
    whole = {(k, "$") for k in after.compare(before)["fixed"]}
    return whole | {
        (k, name)
        for k, checks in after.checks.items()
        for name in (checks - before.checks[k]) & fields[k]
    }


def missing(repairs, batch):
    scores = batch.values
    return {
        (k, name)
        for k, name in repairs
        if not (scores[k] if name == "$" else name in batch.checks[k])
    }


class DevelopmentBatches:
    """Consume SkillOpt's actual BatchSpec positions. Never sample or choose a winner."""

    def __init__(self, train, size):
        self.pool = train
        self.size = size
        self.positions = {c.id: i for i, c in enumerate(train)}
        if len(self.positions) != len(train):
            raise ValueError("开发题 ID 重复")
        self.seen = []
        self.focus = []
        self.initial = None
        self.retained = None
        self.fields = {}
        self.repairs = set()
        self.observed = set()
        self.relapsed = set()
        self.failed_retained = set()
        self.trace = {
            "loader": "skillopt.datasets.base.SplitDataLoader",
            "pool_size": len(train),
            "batch_size": size,
            "batches": [],
            "accepted_recurrence": {"observed_repairs": [], "relapsed": []},
        }

    def advance(self, positions, grader):
        n = len(self.pool)
        expected = min(self.size, n - len(self.seen))
        if (
            not expected
            or not isinstance(positions, list)
            or len(positions) != expected
            or any(type(i) is not int or not 0 <= i < n for i in positions)
            or len(set(positions)) != expected
            or set(positions).intersection(self.positions[c.id] for c in self.seen)
        ):
            raise ValueError("SkillOpt 动态批次存在重复、缺失或越界的开发题")
        self.previous = self.seen
        self.focus = [self.pool[i] for i in positions]
        for c in self.focus:
            self.fields[c.id] = {
                key for key in _checks(grader, c.expected_answer) if "#" not in key
            }
        self.seen = self.previous + self.focus
        self.trace["batches"].append(
            {"positions": positions, "case_ids": [c.id for c in self.focus]}
        )

    def keys(self, cases):
        return [f"D{self.positions[c.id] + 1}" for c in cases]

    async def prepare(self, version, selected, current, original, evaluate, budget):
        """Observe new rows on the seed, then fill any missing rows on the actual SAR parent."""
        if self.initial is None:
            self.initial = version
        same = version.id == self.initial.id
        needed = self.focus if current else self.seen
        budget.require_batch(targets=len(self.focus) + (0 if same else len(needed)))
        seed = await evaluate(self.initial, None, self.focus, "train")
        original = project(self.seen, original, seed)
        if same:
            return original, original
        extra = await evaluate(version, selected, needed, "train")
        working = project(self.seen, current, extra)
        if selected is not None and selected.artifact_version_id == version.id:
            # A rejected step may leave exactly the same winner in use. Its
            # new observations are valid, but are not a new acceptance.
            self.retained = working
        return original, working

    def record(self, attempt, parent, original, candidate, accepted):
        old = self.previous
        history = {
            "case_ids": [c.id for c in old],
            "vs_working": project(old, candidate).compare(project(old, parent)),
            "vs_initial": project(old, candidate).compare(project(old, original)),
            "previous_repairs_missing": sorted(missing(self.repairs, candidate)),
            "previous_repairs": sorted(self.repairs),
            "working_repairs_missing": sorted(missing(self.repairs, parent)),
        }
        if self.retained is not None:
            common = [c for c in old if c.id in self.retained.checks]
            previous = project(common, self.retained)
            history["vs_last_accepted"] = project(common, candidate).compare(previous)
            history["last_accepted_case_ids"] = [c.id for c in common]
        attempt["cross_batch"] = history
        if accepted:
            # Only a subsequent accepted version is a follow-up observation.
            self.failed_retained.update(i for i, ok in candidate.values.items() if not ok)
            self.observed.update(self.repairs)
            self.relapsed.update(missing(self.repairs, candidate))
            if self.retained is not None:
                self.repairs.update(gained(previous, project(common, candidate), self.fields))
            self.repairs.update(gained(original, candidate, self.fields))
            self.retained = candidate
        self.trace["accepted_recurrence"] = {
            "observed_repairs": sorted(self.observed),
            "relapsed": sorted(self.relapsed),
        }

    def finish(self, attempts):
        """Do not infer final outcomes on rows the last accepted draft never answered."""
        if self.retained is None:
            return
        outstanding = missing(self.relapsed, self.retained)
        self.trace["accepted_recurrence"].update(
            recovered_by_final=sorted(self.relapsed - outstanding),
            still_wrong=sorted(outstanding),
        )
        for attempt in attempts:
            history = attempt.get("cross_batch")
            if not history:
                continue
            losses = {
                (row["case_id"], field)
                for row in history["vs_working"]["lost_checks"]
                for field in row["fields"]
            }
            losses.update((k, "$") for k in history["vs_working"]["regressed"])
            measured = {pair for pair in losses if pair[0] in self.retained.checks}
            outstanding = missing(measured, self.retained)
            history["final_retained"] = {
                "correct": sorted(measured - outstanding),
                "still_wrong": sorted(outstanding),
                "unobserved": sorted(losses - measured),
            }
