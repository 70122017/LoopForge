"""Offline only. No provider lookup, credentials, outgoing transport or web route."""

import json
from dataclasses import asdict, replace

from apps.api.app import evaluation_text as text
from packages.evaluation.business_risk import validated_rules
from packages.evaluation.comparison import Candidate, fingerprint
from packages.evaluation.evidence import Receipt, development_batch, partition_plan, score_batch
from packages.evaluation.iteration import (
    DevelopmentHistory,
    annotate_feedback,
    development_goal,
    full_batch_progress,
    measure,
)
from packages.evaluation.iteration_tracks import track_versions
from packages.evaluation.skill_bundle import encode
from packages.loop_core.budget import BudgetConfig, BudgetTracker
from packages.optimizers import execution, iteration_search, skillopt_business, skillopt_runtime


class ScriptedModel:
    """The target only sees rendered messages. The editor receives development feedback."""

    parallel_analysts = True

    def __init__(self, spec):
        self.spec = {k: spec[k] for k in ("selector", "outputs", "answers", "edits")}

    def rule(self, content):
        found = [line for line in content.splitlines() if line in self.spec["outputs"]]
        if len(found) != 1:
            raise ValueError("unrecognized scripted body")
        return found[0]

    def answer(self, request):
        system, user = request["messages"]
        rules = self.spec["outputs"][self.rule(system["content"])]
        raw = user["content"].split("\n{", 1)[1]
        data, _ = json.JSONDecoder().raw_decode("{" + raw)
        chosen = rules.get(data[self.spec["selector"]], rules["*"])
        return encode(self.spec["answers"][chosen])

    def edit(self, step, stage, messages, parent):
        if stage in ("slow_update", "meta_skill"):
            return encode({stage + "_content": f"offline {stage} {step}"})
        if stage == "lr_autonomous":
            return encode({"learning_rate": 1, "reasoning": "offline"})
        if stage == "analyst" and "Successful Trajectories" in messages[1]:
            return encode({"patch": {"reasoning": "preserve", "edits": []}})
        old = self.rule(parent)
        new = self.spec["edits"][step - 1]
        proposal = parent.replace(old, new)
        if stage == "merge":
            return encode({"edits": [{"op": "replace", "target": old, "content": new}]})
        if stage == "ranking":
            return encode({"selected_indices": [0]})
        if stage == "analyst" and "Failed Trajectories" in messages[1]:
            return encode(
                {
                    "patch": {
                        "reasoning": "offline",
                        "edits": [{"op": "replace", "target": old, "content": new}],
                    }
                }
            )
        if stage == "gepa":
            return "```\n" + proposal + "\n```"
        if stage == "direct":
            return encode({"reasoning": "offline", "prompt": proposal})
        raise ValueError("unsupported simulation stage: " + stage)


def answer_model(bundle, spec):
    return text.AnswerModel(
        model=bundle.config.model,
        **{k: spec[k] for k in ("max_tokens", "token_param") if k in spec},
    )


def initial_body(bundle):
    return bundle.skill.split("\n---\n", 1)[1].strip()


def request_body(bundle, target, body, uid, *, api=None):
    if api is None:
        api = answer_model(bundle, {})
    return text.payload(api, bundle.tasks[uid], body, bundle.config.grader, target, document=False)


def target_answer(model, request, key, partition, *, fresh=False, batch=None):
    """The transport may record provenance. Never put case metadata in the model input."""
    if hasattr(model, "answer_at"):
        return model.answer_at(
            request,
            partition=partition,
            case=key.case,
            repeat=key.repeat,
            body_sha=key.candidate,
            batch=batch,
            fresh=fresh,
        )
    if fresh and hasattr(model, "fresh_answer"):
        return model.fresh_answer(request)
    return model.answer(request)


def _validation_panel(run, index, body_sha, *, final=False):
    if type(index) is not int or not 0 <= index < len(run["batches"]):
        raise ValueError("invalid validation batch index")
    batch = run["batches"][index]
    if (
        batch["partition"] != "validation"
        or batch["body_sha"] != body_sha
        or batch.get("final_validation", False) != final
    ):
        raise ValueError("validation batch mismatch")
    return {t["case"]: float(t["passed"]) for t in batch["trials"]}


def verify_trace(run, train):
    """Check evidence lineage without scoring a draft or changing a native decision."""
    versions = run["versions"]
    steps = run["steps"]
    edits = run["edits"]
    if any(e["round"] not in range(1, len(steps) + 1) for e in edits):
        raise ValueError("unbound editor request")
    for event in run["events"]:
        detail = event["detail"]
        if event["sha"] != fingerprint(detail) or event["event"] != detail["event"]:
            raise ValueError("optimizer event mismatch")
        if event["event"] == "history" and not 0 < detail["step"] < event["step"] <= len(steps):
            raise ValueError("history round mismatch")
    native = run.get("native", {})
    official = native.get("profile") == skillopt_business.PROFILE
    if official:
        # Archived receipts predate explicit batch references.
        for stage, origin in (("final", "current_origin"), ("best", "best_origin")):
            if f"{stage}_validation_batch" not in native:
                continue
            body = versions[str(native["origins"][native[origin]])]
            index = native[f"{stage}_validation_batch"]
            scores = _validation_panel(
                run,
                index,
                fingerprint(body),
                final=not native["final_validation_reused"]
                and index == native["final_validation_batch"],
            )
            if (
                not scores
                or sum(scores.values()) / len(scores) != native["trace"][f"{stage}_selection_hard"]
            ):
                raise ValueError(f"{stage} validation score mismatch")
        expected_batches = []
        slow_at = {}
        for epoch in native["trace"]["epochs"]:
            if sorted(i for batch in epoch["batches"] for i in batch) != list(range(len(train))):
                raise ValueError("invalid epoch coverage")
            expected_batches.extend([[train[i] for i in b] for b in epoch["batches"]])
        if len(expected_batches) != len(steps):
            raise ValueError("incomplete epoch trace")
        for record in run["events"]:
            if record["event"] == "slow_document":
                detail = record["detail"]
                if (
                    versions[detail["origin"]] != detail["content"]
                    or versions[str(steps[record["step"] - 1]["retained"])] != detail["parent"]
                ):
                    raise ValueError("slow document mismatch")
                slow_at[record["step"]] = detail["origin"]
        paired = {}
        for row in native["cross"]:
            if "batch" in row:
                batch = run["batches"][row["batch"]]
                source = versions[str(native["origins"][row["origin"]])]
                paired.setdefault(row["epoch"], []).append(
                    (row["phase"], [trial["case"] for trial in batch["trials"]])
                )
                if (
                    row["batch_sha"] != fingerprint(batch)
                    or batch["body_sha"] != fingerprint(source)
                    or batch["partition"] != "development"
                    or any(t["reused"] or t["case"] not in train for t in batch["trials"])
                ):
                    raise ValueError("cross-epoch evidence mismatch")
            elif fingerprint(row["messages"]) != row["request_sha"]:
                raise ValueError("cross-epoch edit mismatch")
        for epoch in native["trace"]["epochs"]:
            pair = paired.pop(epoch["epoch"], [])
            if not pair and not epoch["slow_pairs"]:
                continue
            if (
                len(pair) != 2
                or pair[0][0] != "rollout_prev"
                or pair[1][0] != "rollout_curr"
                or pair[0][1] != pair[1][1]
                or len(set(pair[0][1])) != epoch["slow_pairs"]
            ):
                raise ValueError("cross-epoch rollout pair mismatch")
        if paired:
            raise ValueError("unexpected cross-epoch rollout")
    ordinary_cases = {}
    previous_batch = -1
    for index, step in enumerate(steps, 1):
        source = step["development_batch"]
        if not previous_batch < source < len(run["batches"]):
            raise ValueError("invalid parent batch")
        previous_batch = source
        if "validation_batch" in step:
            validation = step["validation_batch"]
            scores = _validation_panel(run, validation, step["body_sha"])
            if step["validation"] != scores or (
                run["engine"] == "gepa" and run["batches"][validation]["round"] != index
            ):
                raise ValueError("validation evidence mismatch")
        batch = run["batches"][source]
        ids = [t["case"] for t in batch["trials"]]
        if (
            step["round"] != index
            or batch["partition"] != "development"
            or ids != step["development_ids"]
            or (ids != expected_batches[index - 1] if official else sorted(ids) != sorted(train))
            or step["cached_answers"] != sum(t["reused"] for t in batch["trials"])
            or step["batch_sha"] != fingerprint(batch)
            or batch["body_sha"] != step["parent_sha"]
            or step["progress_sha"] != fingerprint(step["development_progress"])
        ):
            raise ValueError("development evidence mismatch")
        if official:
            ordinary_cases[source] = set(ids)
            progress = step["development_progress"]
            # Old serialized runs predate batch references. New ones must never
            # cite a future, validation, or slow-update batch as an ordinary visit.
            if progress and "sources" in progress:
                sources = progress["sources"]
                if (
                    set(sources) != ordinary_cases[source]
                    or not progress["by_case"].keys() <= ordinary_cases[source]
                    or any(
                        refs.get("current") != source
                        or any(uid not in ordinary_cases.get(i, ()) for i in refs.values())
                        for uid, refs in sources.items()
                    )
                ):
                    raise ValueError("invalid development sources")
        draft = index if str(index) in versions else None
        if official:
            last = steps[index - 2]["retained"] if index > 1 else 0
            lineage = step["parent"] == slow_at.get(index - 1, last) and step["retained"] == (
                index if step["decision"] in {"accept", "accept_new_best"} else step["parent"]
            )
        else:
            lineage = 0 <= step["parent"] < index and 0 <= step["retained"] <= index
        if (
            step["proposal"] != draft
            or step["body_sha"] != (fingerprint(versions[str(index)]) if draft else None)
            or not lineage
            or any(
                str(step[key]) not in versions
                or step[key + "_sha"] != fingerprint(versions[str(step[key])])
                for key in ("parent", "retained")
            )
        ):
            raise ValueError("version lineage mismatch")
        requests = [e for e in edits if e["round"] == index]
        if step["edit_stages"] != [e["stage"] for e in requests] or any(
            e["request_sha"] != fingerprint(e["messages"])
            or e["parent_sha"] != step["parent_sha"]
            or e["feedback_sha"] != step["feedback_sha"]
            or e["progress_sha"] != step["progress_sha"]
            for e in requests
        ):
            raise ValueError("editor evidence mismatch")
    final = native["origins"][native["best_origin"]] if official else steps[-1]["retained"]
    second = steps[1]["incumbent" if official else "retained"]
    if run["milestones"]["final"] != final or run["milestones"]["second"] != second:
        raise ValueError("final recommendation mismatch")
    if "round_versions" in run:
        track_versions(run)


class Lane:
    """Per-engine ledger. Cache only within this run and only identical target requests."""

    def __init__(self, bundle, bindings, target, engine, spec, model, *, progress_feedback=True):
        self.progress_feedback = progress_feedback
        self.bundle, self.bindings, self.target, self.engine = bundle, bindings, target, engine
        self.model = model
        self.api = answer_model(bundle, spec)
        self.skillopt_profile = spec.get("skillopt_profile", skillopt_business.PROFILE)
        self.official = engine == "skillopt" and self.skillopt_profile == skillopt_business.PROFILE
        self.seed, self.rounds = spec["seed"], spec["rounds"]
        if self.official:
            self.seed = spec.get("skillopt_seed", skillopt_runtime.defaults()["seed"])
            steps = skillopt_business.steps_for(sum(b.partition == "train" for b in bindings))
            if steps > self.rounds:
                raise ValueError(f"SkillOpt 四周期需要 {steps} 个普通步，超过任务上限")
            self.rounds = steps
        self.critical = tuple(spec["critical"])
        self.budget = BudgetTracker(
            BudgetConfig(
                max_rounds=self.rounds,
                max_target_calls=spec["target_limit"],
                max_optimizer_calls=spec["edit_limit"],
            )
        )
        self.train = [b.case.case for b in bindings if b.partition == "train"]
        self.rules = validated_rules(
            bundle.config.grader,
            {uid: bundle.items[uid] for uid in self.train},
            spec.get("risk_rules", []),
        )
        self.goal = development_goal(
            spec["goal"],
            self.critical,
            grader=bundle.grader,
            rules=[rule.model_dump() for rule in self.rules],
        )
        self.valid = [b.case.case for b in bindings if b.partition == "validation"]
        self.ids = {b.case.case: b.db_id for b in bindings}
        self.versions = {0: initial_body(bundle)}
        self.steps, self.events, self.batches, self.edits = [], [], [], []
        self.native, self.cache, self.validation_cache = {}, {}, {}
        self.development_batches = {}
        self.reused_validation = 0
        self.sources = {}
        self.development_scores = {}
        self.first_entry = None
        if self.official:
            self.history = DevelopmentHistory(
                fingerprint(self.versions[0]), self.train, self.critical
            )

    def request(self, content, uid):
        return request_body(self.bundle, self.target, content, uid, api=self.api)

    def question(self, uid):
        if uid not in self.train:
            raise ValueError("non-development reflection input")
        return self.request(self.versions[0], uid)["messages"][-1]["content"]

    def reference(self, uid):
        if uid not in self.train:
            raise ValueError("non-development reference")
        return self.bundle.reference(self.bundle.items[uid])

    def check_messages(self, messages):
        """Business packs may additionally reject validation-specific identifiers."""

    def prepare_edit(self, step, stage, messages, parent):
        """Validate lineage and take the call slot on the lane's owning thread."""
        self.check_messages(messages)
        source, evidence = self.sources[step]
        if parent is not None and parent != source:
            raise ValueError("editor parent differs from development rollout")
        self.budget.record_call("optimizer")
        return source, {
            "round": step,
            "stage": stage,
            "parent_sha": fingerprint(source),
            "feedback_sha": evidence["feedback_sha"],
            "progress_sha": evidence["progress_sha"],
            "messages": messages,
            "request_sha": fingerprint(messages),
        }

    def edit(self, step, stage, messages, parent):
        source, record = self.prepare_edit(step, stage, messages, parent)
        reply = self.model.edit(step, stage, messages, source)
        self.edits.append({**record, "response": reply})
        return reply

    def batch(self, content, partition, ids=None, *, fresh=False):
        arm = Candidate(fingerprint(content), {self.bundle.config.business: fingerprint(content)})
        base = replace(self.bundle.plan("imported"), candidates=(arm,), comparisons=())
        plan = partition_plan(base, self.bindings, partition)
        if ids is not None:
            plan = development_batch(plan, ids)
        requests = []
        for key, contract in plan.expected():
            request = self.request(content, key.case)
            requests.append((key, contract, request, fingerprint(request)))
        # When the official trainer asks to re-evaluate an unchanged parent,
        # identical request bytes still represent a new observation.
        resample = fresh or (
            self.official
            and partition == "development"
            and any(h in self.cache for *_, h in requests)
        )
        self.budget.require_batch(
            targets=len(requests)
            if resample
            else len({h for _, _, _, h in requests} - self.cache.keys())
        )
        receipts, ledger = [], []
        for key, contract, data, h in requests:
            reused = not resample and h in self.cache
            if not reused:
                self.budget.record_call("target")
                answer = target_answer(
                    self.model, data, key, partition, fresh=resample, batch=len(self.batches)
                )
                if not text.valid_text(answer):
                    raise ValueError("incomplete training batch")
                if not fresh:
                    self.cache[h] = answer
            else:
                answer = self.cache[h]
            receipts.append(
                Receipt(
                    key,
                    contract,
                    self.ids[key.case],
                    answer,
                    trace=fingerprint([key.case, h, answer]),
                )
            )
            ledger.append(
                {
                    "case": key.case,
                    "contract": contract,
                    "request_sha": h,
                    "reused": reused,
                    "answer": answer,
                }
            )
        checked, projection = score_batch(
            self.bundle, plan, self.bindings, receipts, development_ids=ids, risk_rules=self.rules
        )
        if checked.issues:
            raise ValueError("incomplete training batch")
        if partition == "development" and not fresh:
            panel = {(key.case, key.repeat): row for key, row in checked.valid.items()}
            if self.official:
                self.history.observe(len(self.batches), panel)
            else:
                self.development_scores[arm.id] = panel
        for rec, r in zip(receipts, ledger, strict=True):
            grade = checked.valid[rec.key]
            r.update(passed=grade.passed, fields=grade.fields)
        batch = {"partition": partition, "body_sha": arm.id, "trials": ledger}
        if self.engine == "gepa" and partition == "development":
            if all(t["reused"] for t in ledger):
                batch["source_batch"] = self.development_batches[arm.id]
            else:
                self.development_batches[arm.id] = len(self.batches)
        self.batches.append(batch)
        return projection

    def development(self, content, ids=None, *, fresh=False):
        if (
            not getattr(self, "official", False)
            and ids is not None
            and (len(ids) != len(self.train) or set(ids) != set(self.train))
        ):
            raise ValueError("incomplete or duplicate development sample")
        rows = (
            self.batch(content, "development", ids, fresh=True)
            if fresh
            else self.batch(content, "development", ids)
        ).development
        if [r["key"]["case"] for r in rows] != list(self.train if ids is None else ids):
            raise ValueError("development order mismatch")
        return {
            r["key"]["case"]: {
                "question": self.question(r["key"]["case"]),
                **iteration_search.development_text(
                    self.reference(r["key"]["case"]),
                    r["actual"],
                    skillopt_grader=self.bundle.grader if self.official else None,
                ),
                "passed": r["passed"],
                "reason": r["reason"],
                "errors": r["errors"],
                "correct_fields": r["correct_fields"],
                **({"business_risks": r["business_risks"]} if "business_risks" in r else {}),
            }
            for r in rows
        }

    def progress(self, content, completed, *, batch=None):
        if self.official:
            return self.history.progress(fingerprint(content), self.first_entry, batch=batch)
        current = self.development_scores.get(fingerprint(content))
        if current is None or len(current) != len(self.train):
            return None
        parents = [fingerprint(body) for body, _ in self.sources.values()]
        return full_batch_progress(
            self.development_scores, parents, current, self.critical, self.first_entry, completed
        )

    def feedback(self, step, parent, ids=None):
        """Bind a round to the parent's scored development batch, never to a trial draft."""
        if step != len(self.sources) + 1:
            raise ValueError("invalid feedback round")
        rows = self.development(parent, ids)
        progress = self.progress(parent, step - 1, batch=len(self.batches) - 1)
        self.sources[step] = (
            parent,
            {
                **annotate_feedback(
                    self.goal, rows, progress, include_progress=self.progress_feedback
                ),
                "development_batch": len(self.batches) - 1,
                "batch_sha": fingerprint(self.batches[-1]),
                "cached_answers": sum(t["reused"] for t in self.batches[-1]["trials"]),
            },
        )
        if self.official and hasattr(self.model, "record_feedback"):
            self.model.record_feedback(step, progress, self.steps)
        return rows

    def validation_scores(self, content, *, observe=False):
        """A new engine rollout must bypass both the score and the answer cache."""
        seen = content in self.validation_cache
        if seen and not observe:
            self.reused_validation += len(self.valid)
        else:
            scores = self.batch(content, "validation", fresh=seen).selection_scores
            self.validation_cache[content] = dict(zip(self.valid, scores, strict=True))
        return self.validation_cache[content]

    def validation(self, content):
        values = self.validation_cache.get(content) or self.validation_scores(content)
        return sum(values.values()) / len(self.valid)

    def record(self, step, parent, content, action, retained, **meta):
        if (
            parent not in self.versions
            or step != len(self.steps) + 1
            or step not in self.sources
            or self.sources[step][0] != self.versions[parent]
        ):
            raise ValueError("invalid lineage")
        if content is not None:
            self.versions[step] = content
            if self.first_entry is None and (
                retained == step or meta.get("pool_index") is not None
            ):
                self.first_entry = (step, fingerprint(content))
        self.steps.append(
            {
                "round": step,
                "proposal": step if content is not None else None,
                "parent": parent,
                "parent_sha": fingerprint(self.versions[parent]),
                "body_sha": fingerprint(content) if content else None,
                "decision": action,
                "retained": retained,
                "retained_sha": fingerprint(self.versions[retained]),
                **self.sources[step][1],
                "edit_stages": [e["stage"] for e in self.edits if e["round"] == step],
                **meta,
            }
        )

    async def search(self):
        if self.engine == "direct":
            best = await execution.execute(execution.Direct(self))
        elif self.engine == "gepa":
            best = await iteration_search.gepa(self)
        elif self.engine == "skillopt":
            best = await iteration_search.skillopt(self)
        else:
            raise ValueError("unknown optimizer")
        if len(self.steps) != self.rounds or (
            not self.official and best != self.steps[-1]["retained"]
        ):
            raise ValueError("incomplete training")
        first = next(
            (
                s["round"]
                for s in self.steps
                if s["retained"] == s["round"] or s.get("pool_index") is not None
            ),
            None,
        )
        for row in self.steps:
            if self.official or self.engine == "gepa":
                # Unvalidated proposals have no score, even if an identical text was scored.
                row.setdefault("validation", None)
            else:
                row["validation"] = self.validation_cache.get(self.versions.get(row["proposal"]))
            # SkillOpt normally evaluates a draft only on validation until a later
            # training rollout. Do not infer missing development outcomes or spend a call.
            if self.official:
                row["candidate_vs_parent"] = self.history.candidate_comparison(
                    row["development_batch"], row["body_sha"]
                )
                continue
            trial = self.development_scores.get(row["body_sha"])
            row["candidate_vs_parent"] = (
                measure(self.development_scores[row["parent_sha"]], trial, self.critical)
                if trial is not None
                and trial.keys() == self.development_scores[row["parent_sha"]].keys()
                else None
            )
        additional = sum("messages" in row for row in self.native.get("cross", []))
        if (
            self.budget.state.calls.get("target", 0)
            != sum(not t["reused"] for b in self.batches for t in b["trials"])
            or self.budget.state.calls.get("optimizer", 0) != len(self.edits) + additional
        ):
            raise ValueError("unbalanced simulation ledger")
        result = {
            "engine": self.engine,
            "steps": self.steps,
            "native": self.native,
            "final_development": self.progress(self.versions[best], self.rounds),
            "versions": {str(k): v for k, v in self.versions.items()},
            "milestones": {
                "original": 0,
                "first": first,
                "second": self.steps[1]["retained"],
                "final": best,
            },
            "budget": asdict(self.budget.config),
            "calls": self.budget.state.calls,
            "validation_cache_hits": self.reused_validation,
            "reused": sum(t["reused"] for b in self.batches for t in b["trials"]),
            "batches": self.batches,
            "edits": self.edits,
            "events": self.events,
        }
        if self.official:
            if first is None and best != 0:
                result["milestones"]["first"] = best
                result["first_round"] = self.native["best"]
            result["milestones"]["second"] = self.steps[1]["incumbent"]
        if self.skillopt_profile != "legacy":
            result["round_versions"] = track_versions(result)
        verify_trace(result, self.train)
        return result
