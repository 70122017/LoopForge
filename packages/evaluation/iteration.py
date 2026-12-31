"""Paired metrics shared by local acceptance and development-only feedback."""

from .comparison import fingerprint, pair_metrics
from .skill_bundle import encode


def numeric_tolerance(grader):
    if grader is not None and grader.kind == "numeric":
        return {"abs_tol": grader.abs_tol, "rel_tol": grader.rel_tol}
    return None


def development_goal(goal, critical, *, grader=None, rules=()):
    text = (
        f"{goal}\n开发目标：相对原稿提高整题正确数，保住原对题和关键字段"
        f"{encode(critical)}。保持已有修复，纠正复发和连续失败。"
        "development_progress 按开发题对照原稿，vs_previous 对照上个不同的实际父稿。"
    )
    if tolerance := numeric_tolerance(grader):
        text += (
            "\n受测模型须答单个数值，判分条件为 |作答值 - 参考值| <= max(abs_tol, |参考值| * rel_tol)。"
            + encode(tolerance)
        )
    if rules:
        text += (
            "\n按开发题参考结果判断业务风险，high 为偏高，low 为偏低，error 为字段错误。"
            + encode(rules)
        )
    return text


def measure(original, final, critical):
    if original.keys() != final.keys():
        raise ValueError("unpaired observations")
    pairs = [(a, final[k]) for k, a in original.items()]
    critical = set(critical)
    totals = pair_metrics(pairs)
    lost = [
        {"case": a.key.case, "repeat": a.key.repeat, "fields": sorted(loss)}
        for a, b in pairs
        if (loss := (a.correct - b.correct) & critical)
    ]
    prior = sum(a.passed for a, b in pairs)
    return {
        **totals,
        "critical_losses": lost,
        "original_correct": prior,
        "repair_rate": totals["fixed"] / (len(pairs) - prior) if prior < len(pairs) else None,
        "harm_rate": totals["harmed"] / prior if prior else None,
        "original_wrong": len(pairs) - prior,
        "net": totals["fixed"] - totals["harmed"],
    }


def first_repairs(original, first, final):
    if original.keys() != first.keys() or original.keys() != final.keys():
        raise ValueError("unpaired first repairs")
    fixed = [k for k, r in first.items() if r.passed and not original[k].passed]
    relapsed = sum(not final[k].passed for k in fixed)
    return {
        "fixed": len(fixed),
        "relapsed": relapsed,
        "relapse_rate": relapsed / len(fixed) if fixed else None,
    }


def _change(before, now, critical):
    delta = {}
    if before.passed != now.passed:
        delta["fixed" if now.passed else "harmed"] = True
    gained, lost = before.changes_to(now)
    if gained:
        delta["gained_fields"] = sorted(gained)
    if lost:
        delta["lost_fields"] = sorted(lost)
        if important := critical.intersection(lost):
            delta["critical_losses"] = sorted(important)
    return delta


def _checked_body(original, panel, critical):
    if not panel or panel.keys() != original.keys():
        raise ValueError("unpaired development observations")
    body = next(iter(panel.values())).key.candidate
    for key, row in panel.items():
        seed = original[key]
        if (
            row.key.candidate != body
            or row.key.partition != "development"
            or row.key.repeat != 1
            or key != (row.key.case, row.key.repeat)
            or row.key.business != seed.key.business
            or row.status != "scored"
            or type(row.passed) is not bool
            or row.fields.keys() != seed.fields.keys()
            or row.grader_sha != seed.grader_sha
            or row.answer_sha != seed.answer_sha
            or not critical.issubset(row.fields)
        ):
            raise ValueError("incompatible development evidence")
    return body


def development_progress(path, critical, first=None):
    """Only actual parents, in order. first is supplied only after a comparable follow-up."""
    if not path or not path[0]:
        raise ValueError("missing development observations")
    original = path[0]
    critical = set(critical)
    observations = []
    for panel in path:
        body = _checked_body(original, panel, critical)
        # An unchanged parent served from cache provides no new observation.
        if not observations or body != observations[-1][0]:
            observations.append((body, panel))
    if first is not None:
        _checked_body(original, first, critical)
    current = path[-1]
    previous = observations[-2][1] if len(observations) > 1 else None
    changes = {}
    for key, now in current.items():
        delta = _change(original[key], now, critical)
        if len(observations) > 2 and (edge := _change(previous[key], now, critical)):
            delta["vs_previous"] = edge
        streak = 0
        for _, panel in reversed(observations):
            if panel[key].passed:
                break
            streak += 1
        if streak >= 2:
            delta["consecutive_failures"] = streak
        if first is not None and not original[key].passed and first[key].passed and not now.passed:
            delta["first_repair_relapsed"] = True
        if now.passed and not original[key].passed:
            repaired = False
            for _, panel in observations[1:-1]:
                if repaired and not panel[key].passed:
                    delta["recovered_after_relapse"] = True
                    break
                repaired |= panel[key].passed
        if delta:
            changes[key[0]] = delta
    return {
        "vs_original": measure(original, current, critical),
        "vs_previous": measure(previous, current, critical) if previous else None,
        "first_repairs": first_repairs(original, first, current) if first is not None else None,
        "consecutive_failures": sum("consecutive_failures" in row for row in changes.values()),
        "by_case": changes,
    }


def full_batch_progress(scores, parents, current, critical, first_entry, completed):
    """Use only actual parent visits, plus the first admission after a later round."""
    path = [scores[body] for body in parents]
    first = None
    if first_entry and completed > first_entry[0]:
        first = scores.get(first_entry[1])
    return development_progress([*path, current], critical, first)


def annotate_feedback(goal, rows, progress, *, include_progress=True):
    """Attach each change to its own case before sealing the editor's evidence."""
    if include_progress:
        for uid, change in (progress or {"by_case": {}})["by_case"].items():
            rows[uid]["development_progress"] = change
    return {
        "feedback_sha": fingerprint([goal, rows]),
        "development_progress": progress,
        "progress_sha": fingerprint(progress),
        "development_ids": list(rows),
    }


class DevelopmentHistory:
    """Independent ordinary rollouts. A body identifies a version, never an observation."""

    def __init__(self, seed, train, critical):
        self.seed = seed
        self.critical = set(critical)
        self.history = {(uid, 1): [] for uid in train}
        self.batches = {}

    def observe(self, index, panel):
        if index <= max(self.batches, default=-1) or not panel.keys() <= self.history.keys():
            raise ValueError("invalid development batch")
        # Check both the partition and the reference/field contract across visits.
        baseline = {
            k: self.history[k][0][1] if self.history[k] else row for k, row in panel.items()
        }
        _checked_body(baseline, panel, self.critical)
        self.batches[index] = dict(panel)
        for key, row in panel.items():
            self.history[key].append((index, row))

    def candidate_comparison(self, index, body):
        """Pair only cases actually retested with the next distinct draft."""
        parent = self.batches[index]
        if not body or body == next(iter(parent.values())).key.candidate:
            return None
        trial, sources = {}, {}
        for later, panel in self.batches.items():
            if later <= index:
                continue
            if next(iter(panel.values())).key.candidate != body:
                break
            for key in parent:
                if key in panel and key not in trial:
                    trial[key] = panel[key]
                    sources[key[0]] = later
        if not trial:
            return None
        return {
            **measure({k: parent[k] for k in trial}, trial, self.critical),
            "parent_batch": index,
            "candidate_batches": sources,
        }

    def _references(self, visits, first_entry):
        """Never backfill a missing seed score with another version's answer."""
        refs = {"current": visits[-1]}
        body = visits[-1][1].key.candidate
        if visits[0][1].key.candidate == self.seed:
            refs["original"] = visits[0]
            if first_entry and first_entry[1] not in (self.seed, body):
                first_batch = list(self.batches)[first_entry[0] - 1]
                for index, row in visits[:-1]:
                    if index > first_batch and row.key.candidate == first_entry[1]:
                        refs["first"] = (index, row)
                        break
        for index, row in reversed(visits[:-1]):
            role = "repeat" if row.key.candidate == body else "previous"
            refs.setdefault(role, (index, row))
        return refs

    def _case_change(self, refs, visits):
        now = refs["current"][1]
        delta = {}
        if "original" in refs and now.key.candidate != self.seed:
            before = refs["original"][1]
            delta.update(_change(before, now, self.critical))
            if "first" in refs and not before.passed and refs["first"][1].passed and not now.passed:
                delta["first_repair_relapsed"] = True
        if (
            "previous" in refs
            and refs.get("original") != refs["previous"]
            and (edge := _change(refs["previous"][1], now, self.critical))
        ):
            delta["vs_previous"] = edge
        if "repeat" in refs:
            earlier = refs["repeat"][1]
            delta["same_body_repeat"] = {
                "before_passed": earlier.passed,
                "now_passed": now.passed,
                **_change(earlier, now, self.critical),
            }
        # Use the last observation per consecutive version. Sampling the same
        # parent twice does not make a second failed revision.
        versions = []
        for _, row in visits:
            if versions and versions[-1].key.candidate == row.key.candidate:
                versions[-1] = row
            else:
                versions.append(row)
        streak = 0
        for row in reversed(versions):
            if row.passed:
                break
            streak += 1
        if streak >= 2:
            delta["consecutive_failures"] = streak
        if delta.get("fixed"):
            repaired = False
            for row in versions[1:-1]:
                if repaired and not row.passed:
                    delta["recovered_after_relapse"] = True
                    break
                repaired |= row.passed
        return delta

    def progress(self, body, first_entry, *, batch=None):
        """Use the current batch for training, latest per-case evidence for a frozen body."""
        panels = {k: {} for k in ("current", "original", "previous", "first", "repeat")}
        changes, sources = {}, {}
        keys = self.batches[batch] if batch is not None else self.history
        for key in keys:
            visits = self.history[key].copy()
            while visits and (
                visits[-1][1].key.candidate != body
                or (batch is not None and visits[-1][0] != batch)
            ):
                visits.pop()
            if not visits:
                if batch is not None:
                    raise ValueError("wrong development parent")
                continue
            refs = self._references(visits, first_entry)
            sources[key[0]] = {role: index for role, (index, _) in refs.items()}
            for role, (_, row) in refs.items():
                panels[role][key] = row
            if delta := self._case_change(refs, visits):
                changes[key[0]] = delta
        current = panels.pop("current")
        if not current:
            return None

        def comparison(before):
            if not before:
                return None
            return measure(before, {k: current[k] for k in before}, self.critical)

        first = panels["first"]
        if not first_entry:
            status = "no_first_admission"
        elif first_entry[1] in (self.seed, body):
            status = "same_body"
        else:
            status = "measured" if first else "no_paired_ordinary_rollouts"
        return {
            "first_repair_status": status,
            "same_body_as_original": body == self.seed,
            "coverage": {
                "total": len(self.history),
                "observed": len(current),
                **{role: len(panel) for role, panel in panels.items()},
            },
            "sources": sources,
            "vs_original": comparison(panels["original"]),
            "vs_previous": comparison(panels["previous"]),
            "same_body_repeat": comparison(panels["repeat"]),
            "first_repairs": first_repairs(
                {k: panels["original"][k] for k in first}, first, {k: current[k] for k in first}
            )
            if first
            else None,
            "consecutive_failures": sum("consecutive_failures" in row for row in changes.values()),
            "by_case": changes,
        }
