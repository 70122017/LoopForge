"""Serve the official SkillOpt trainer from the existing async website runner."""

from __future__ import annotations

import hashlib
import json
import re
from difflib import SequenceMatcher

from apps.api.app.models import ArtifactVersion, Candidate, CandidateStatus, RunPhase
from packages.evaluation.comparison import fingerprint as body_fingerprint
from packages.evaluation.iteration_grading import load_grader
from packages.evaluation.judge import RegressionChecker
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers import execution, skillopt_business
from packages.optimizers import skillopt_appendix as sar
from packages.optimizers import skillopt_rewrite as rewrite
from packages.optimizers import skillopt_runtime as runtime
from packages.optimizers.iteration_search import skillopt_trajectory
from packages.optimizers.site_feedback import SiteFeedback
from packages.optimizers.skillopt_batches import DevelopmentBatches, gained, project
from packages.optimizers.skillopt_combination import recheck, render_feedback, review_combination
from packages.optimizers.skillopt_decisions import (
    decision_context,
    development_snapshot,
    field_score,
)
from packages.optimizers.skillopt_fields import _checks
from packages.optimizers.skillopt_measurements import (
    compact_repeats,
    history_sample,
    repeat_measurement,
)
from packages.optimizers.skillopt_probes import ProbeError, ProposalTrials, fingerprint
from packages.optimizers.skillopt_retention import entry_evidence, selected_outcomes
from packages.optimizers.skillopt_review import (
    Batch,
    DevelopmentBasis,
    UnsafeEdit,
    check_patch,
    check_protected,
    contract_change,
    development_failure,
    development_feedback,
    development_pairs,
    edit_identity,
    exact_pool_matches,
    field_checks,
    history_audit,
    paired_results,
    proposal_summary,
    protection_diagnostic,
    protection_guidance,
    reflection_reason,
    review_system,
)
from packages.optimizers.skillopt_runtime import train as _train
from packages.optimizers.web import SearchOutcome


def _response_issue(stage, response, item_key="edits"):
    """Identify recoverable wire errors. Never generate a patch or select an index."""
    if stage not in {"analyst", "ranking", "rewrite"} or response.finish_reason != "stop":
        return None
    data = response.parsed
    raw = response.content
    if not isinstance(raw, str) or not raw.strip():
        return None
    if data is None:
        try:
            json.loads(raw)
        except json.JSONDecodeError as exc:
            issue = {"code": "invalid_json", "position": exc.pos, "message": exc.msg}
        else:
            return None  # A valid JSON scalar/array is not an optimizer object.
    elif not isinstance(data, dict):
        return None
    elif stage == "rewrite" and "new_skill" not in data:
        issue = {"code": "missing_field", "field": "new_skill"}
    elif (
        stage == "rewrite" and isinstance(data["new_skill"], str) and not data["new_skill"].strip()
    ):
        issue = {"code": "empty_field", "field": "new_skill"}
    elif stage == "analyst" and "patch" not in data:
        issue = {"code": "missing_field", "field": "patch"}
    elif (
        stage == "analyst" and isinstance(data.get("patch"), dict) and item_key not in data["patch"]
    ):
        issue = {"code": "missing_field", "field": f"patch.{item_key}"}
    elif stage == "ranking" and "selected_indices" not in data:
        issue = {"code": "missing_field", "field": "selected_indices"}
    else:
        return None
    return {**issue, "sha256": hashlib.sha256(raw.encode()).hexdigest()}


def _describe_issue(issue):
    if issue["code"] == "invalid_json":
        return f"优化模型的回复未能解析为完整的 JSON 对象（字符偏移 {issue['position']}）"
    if issue["code"] == "empty_field":
        return f"优化模型的回复中 {issue['field']} 为空"
    return f"优化模型的回复缺少 {issue['field']}"


def _observe_native(call, response, attempt, item_key, system, skill_aware):
    """Read-only telemetry. Do not reserialize the response or curate the input pool."""
    stage = call["stage"]
    if response.finish_reason != "stop":
        raise UnsafeEdit(f"SkillOpt {stage} 回复不完整")
    data = response.parsed if isinstance(response.parsed, dict) else {}
    notes_only = (
        skill_aware and stage == "analyst" and "patch" not in data and data.get("appendix_notes")
    )
    if not notes_only and (issue := _response_issue(stage, response, item_key)):
        call["response_issue"] = issue
    if stage == "rewrite":
        call.update(suggestion_count=len(attempt["selected_suggestions"]), input_verified=True)
    if stage == "slow_update":
        attempt["reasoning"] = data.get("reasoning")
    if stage not in {"analyst", "merge", "ranking"}:
        return
    if stage == "ranking":
        call["requested_indices"] = data.get("selected_indices")
    if stage == "analyst":
        call.update(
            source="failure"
            if system.startswith("You are an expert failure-analysis")
            else "success"
            if system.startswith("You are an expert success-pattern")
            else "unknown",
            reported_batch_size=data.get("batch_size"),
            failure_summary=data.get("failure_summary", []),
        )
        if skill_aware:
            call["appendix_notes"] = data.get("appendix_notes", [])
    payload = data.get("patch") if stage == "analyst" else data
    if not isinstance(payload, dict):
        return
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, str):
        call["reasoning"] = reasoning
    items = payload.get(item_key)
    if stage in {"analyst", "merge"} and isinstance(items, list):
        call["proposals"] = [item for item in items if isinstance(item, dict)]
        if isinstance(reasoning, str):
            if stage == "analyst":
                attempt.setdefault("analysis", []).append(reasoning)
            if not items:
                attempt.setdefault("abstentions", []).append(reasoning)


def _site_document(original: str, content: str) -> str:
    """Restore the upload's line endings without replacing any trainer-authored text."""
    text = skillopt_business.file_text(content)
    if "\r" not in original:
        return text
    if text == skillopt_business.file_text(original):
        return original
    parts = re.split(r"(\r\n|\r|\n)", original)
    endings = parts[1::2]
    if len(set(endings)) == 1:
        return text.replace("\n", endings[0])

    # Mixed uploads have no single delimiter. Keep corresponding source breaks,
    # even when a patch moves the following lines. New lines use the trainer's LF.
    lines = text.split("\n")
    breaks = ["\n"] * (len(lines) - 1)
    match = SequenceMatcher(None, parts[::2], lines, autojunk=False)
    for _, a, b, i, j in match.get_opcodes():
        for source, dest in zip(range(a, b), range(i, j), strict=False):
            if source < len(endings) and dest < len(breaks):
                breaks[dest] = endings[source]
    # A bare CR followed by a new blank LF line must remain two line breaks.
    for i in range(1, len(breaks)):
        if not lines[i] and breaks[i - 1] == "\r" and breaks[i] == "\n":
            breaks[i] = "\r\n"
    return "".join(line + end for line, end in zip(lines[:-1], breaks, strict=True)) + lines[-1]


async def _run_site_defaults(
    runner,
    db,
    run,
    plan,
    llm,
    start,
    train,
    validation,
    budget,
    evaluate,
    batches,
    eval_config,
    regression,
    require_usage,
):
    """Bind the official training events to site versions, scoring and billing."""
    seed = run.run_config.get("optimizer_seed")
    if seed is None:
        seed = runtime.defaults()["seed"]
    if run.max_rounds < skillopt_business.steps_for(len(train)):
        raise ValueError("SkillOpt 的普通步上限不足")
    # Only new SKILL.md submissions pin a header length. Never parse a generated
    # candidate as fresh YAML, even when its body starts with a Markdown rule.
    offset = run.run_config.get("skill_header_length", 0)
    header, original = start.content[:offset], start.content[offset:]
    feedback = (
        SiteFeedback(run, train, original, skillopt=True)
        if "business_iteration" in run.run_config
        else None
    )
    protected_body = [text for text in plan.protected_text if text in original]
    # The native cache keys on the exact in-memory skill, not its site rendering.
    native_text = {"initial_skill": skillopt_business.file_text(original)}
    versions = {"initial_skill": (start, None)}
    candidates, attempts, updates = [], [], []
    log = {
        "profile": skillopt_business.PROFILE,
        "trainer": "skillopt.engine.trainer.ReflACTTrainer",
        "review_protocol": "official_defaults_v1",
        "trajectory_description": "task_goal",
        "upstream_revision": runtime.REVISION,
        "selection": "skillopt.evaluate_gate:hard",
        "versions": {
            "initial_skill": {"version_id": start.id, "body_sha": body_fingerprint(original)}
        },
        "attempts": attempts,
        "slow_updates": updates,
        "batches": batches,
        "training_complete": False,
    }
    # A working document can have the same step number as a different winner.
    # Keep the trainer's origin even for placeholder-only changes and identical text.
    baseline = None
    best_origin = "initial_skill"
    stage = None
    validations = {}
    metadata = {}

    def record_candidate(origin, version, info):
        candidate = Candidate(
            run_id=run.id,
            artifact_version_id=version.id,
            parent_candidate_id=info["parent_candidate_id"],
            round_number=info["round"],
            mutation_strategy=version.mutation_strategy,
            status=CandidateStatus.EVALUATING,
        )
        db.add(candidate)
        db.flush()
        info["candidate_id"] = candidate.id
        versions[origin] = (version, candidate)
        candidates.append(candidate)

    def store(event):
        origin = event["origin"]
        parent, parent_candidate = versions[event["parent_origin"]]
        slow = event["event"] == "slow_document"
        placeholder = slow and event["kind"] == "placeholder"
        strategy = (
            ("skillopt_placeholder" if placeholder else "skillopt_slow_update")
            if slow
            else "skillopt_patch"
        )
        native_text[origin] = event["content"]
        body = _site_document(original, event["content"])
        content = header + body
        if protected_body:
            sar.verify_native(original, parent.content[offset:], body, protected_body, strategy, {})
        if header and any(text not in content for text in plan.protected_text):
            # A caller can also protect a fragment crossing the header/body boundary.
            raise UnsafeEdit("用户指定的保护片段被改动")
        version = ArtifactVersion(
            artifact_id=start.artifact_id,
            parent_version_id=parent.id,
            version_label=f"v{run.id}.{origin}",
            content=content,
            mutation_strategy=strategy,
            change_summary=f"SkillOpt · {origin}",
        )
        db.add(version)
        db.flush()
        log["versions"][origin] = {"version_id": version.id, "body_sha": body_fingerprint(body)}
        info = {
            "origin": origin,
            "round": event["step"],
            "epoch": event["epoch"],
            "version_id": version.id,
            "parent_version_id": parent.id,
            "parent_candidate_id": parent_candidate.id if parent_candidate else None,
        }
        if slow:
            updates.append(info)
            info["decision"] = "placeholder" if placeholder else "injected"
        else:
            attempts[-1].update(info, edits=event["edits"], edit_statuses=event["statuses"])
            info = attempts[-1]
        metadata[origin] = info
        if placeholder:
            versions[origin] = (version, parent_candidate)
            return
        record_candidate(origin, version, info)
        # Native slow updates bypass the ordinary gate. On a cache hit there
        # won't be a rollout either. Bind the score now, before a final re-test
        # of the same text can replace the cached observation.
        if slow and native_text[origin] in validations:
            score(origin)
        # A slow update is a separate cross-epoch stage, not a second ordinary proposal.
        if not slow:
            budget.record_candidate()

    def score(origin):
        version, candidate = versions[origin]
        if not candidate or candidate.artifact_version_id != version.id:
            return
        batch, index = validations[native_text[origin]]
        info = metadata[origin]
        values = batch.values
        changes = batch.compare(baseline)
        # A final promotion may change the winner's delivery score, never its gate.
        if "upstream_action" not in info:
            info["validation_batch"] = index
            if batches[index]["origin"] != origin:
                info["cached_validation_batch"] = index
            info["from_original"] = {"validation": changes}
        candidate.composite_score = sum(values.values()) / len(values)
        candidate.passed_constraints, reasons = runner._evaluate_constraints(
            batch.scores, eval_config, run.run_config
        )
        passed, violations = RegressionChecker.check_regression(
            runner._raw_scores_by_case(baseline.scores, {"accuracy"}),
            runner._raw_scores_by_case(batch.scores, {"accuracy"}),
            metric_directions={"accuracy": eval_config.metrics[0].direction},
            **regression,
        )
        candidate.regression_passed = (
            passed and not changes["regressed"] and not changes["lost_checks"]
        )
        candidate.scores = {
            "accuracy": candidate.composite_score,
            "_raw": {"accuracy": candidate.composite_score},
            "_validation": values,
            "_constraint_violations": reasons,
            "_regression_violations": violations,
        }
        if candidate.mutation_strategy in {"skillopt_slow_update", "skillopt_placeholder"}:
            candidate.status = CandidateStatus.PASSED

    async def rollout(event):
        nonlocal baseline
        origin, part = event["origin"], event["partition"]
        version, candidate = versions[origin]
        if skillopt_business.file_text(version.content[offset:]) != skillopt_business.file_text(
            event["content"]
        ):
            raise ValueError("SkillOpt 业务版本与训练稿不匹配")
        positions = event["positions"]
        valid = part == "validation"
        if part == "train":
            budget.start_round()
            budget.record_round()
            run.current_round = event["step"]
            attempts.append(
                {
                    "round": run.current_round,
                    "epoch": event["epoch"],
                    "calls": [],
                    "parent_origin": origin,
                    "parent_version_id": version.id,
                    "parent_candidate_id": candidate.id if candidate else None,
                    "decision": "skip_no_patches",
                }
            )
        run.phase = (
            RunPhase.BASELINE
            if baseline is None
            else (RunPhase.CANDIDATE_EVALUATION if valid else RunPhase.FAILURE_ANALYSIS)
        )
        rows = validation if valid else [train[i] for i in positions]
        budget.require_batch(targets=len(rows))
        # An epoch-1 placeholder inherits its prior candidate for ancestry only.
        if candidate and candidate.artifact_version_id != version.id:
            candidate = None
        batch = await evaluate(
            version,
            candidate,
            rows,
            part,
            None if valid else positions,
            site_feedback=None if valid else feedback,
        )
        batches[-1].update(origin=origin, version_id=version.id, epoch=event["epoch"])
        if feedback and part == "train":
            index = len(batches) - 1
            attempts[-1].update(
                development_batch=index, cached_answers=0, **feedback.evidence[index]
            )
        if valid:
            if baseline is None:
                baseline = batch
            batches[-1]["final_validation"] = event["final_validation"]
            validations[native_text[origin]] = batch, len(batches) - 1
            if not event["final_validation"]:
                score(origin)
        return batch.results

    async def chat(event):
        nonlocal stage
        stage = event["stage"]
        run.phase = RunPhase.REFLECTING if stage == "analyst" else RunPhase.MUTATING
        tag = "skillopt_" + stage
        user = event["user"]
        if protected_body and stage == "analyst":
            user = json.dumps({"protected_fragments": protected_body}, ensure_ascii=False) + "\n\n" + user
        limits = skillopt_business.output_limits(event, llm.config.max_tokens)
        # Sibling analysts run on the same event loop. Take the request slot
        # before yielding; the transport reserves money before network I/O.
        budget.record_call(tag)
        response = await llm.chat(
            [{"role": "system", "content": event["system"]}, {"role": "user", "content": user}],
            tag=tag,
            max_tokens=limits["effective"],
            response_format={"type": "json_object"},
        )
        budget.record_tokens(response.usage.total_tokens)
        limits["effective"] = response.request_max_tokens
        call = {"stage": stage, "tokens": response.usage.total_tokens, "output_limits": limits}
        if feedback:
            call["request_sha"] = body_fingerprint([event["system"], user])
        attempts[-1]["calls"].append(call)
        budget.require_token_fit()
        if require_usage and not response.usage.total_tokens:
            raise ValueError("SkillOpt 优化模型没有返回 Token 用量，无法核算预算")
        _observe_native(call, response, attempts[-1], "edits", event["system"], False)
        return response.content

    async def observe(event):
        nonlocal best_origin, stage
        kind = event["event"]
        if kind in {"edits", "slow_document"}:
            stage = kind
            store(event)
        elif kind == "gate":
            origin = event["origin"]
            _, candidate = versions[origin]
            batch, index = validations[native_text[origin]]
            if event["validation_batch"] != index:
                raise ValueError("SkillOpt 选稿验证批次不匹配")
            score(origin)  # Validation cache hits have no new rollout.
            accepted = event["action"] != "reject"
            if accepted and feedback:
                feedback.admit(event["step"], versions[origin][0].content[offset:])
            candidate.status = CandidateStatus.PASSED if accepted else CandidateStatus.FILTERED
            info = metadata[origin]
            info.update(
                upstream_action=event["action"],
                decision="accepted" if accepted else "rejected",
                ordinary_origin=event["current_origin"],
            )
            parent = native_text[event["parent_origin"]]
            if parent in validations:
                info["validation"] = batch.compare(validations[parent][0])
            if event["action"] == "accept_new_best":
                best_origin = origin
            db.commit()

    try:
        result = await skillopt_business.train(
            prompt=native_text["initial_skill"],
            # The classic API may share a total input+output token balance.
            # Its raw HTTP client cannot reserve input tokens before dispatch.
            parallel_analysts=budget.remaining_tokens() is None,
            train_ids=[c.id for c in train],
            validation_ids=[c.id for c in validation],
            seed=seed,
            rollout=rollout,
            chat=chat,
            observe=observe,
        )
    except (ResourceBudgetExhausted, IncompleteBatch, UnsafeEdit) as exc:
        if baseline is None:
            raise
        if isinstance(exc, ResourceBudgetExhausted):
            kind = "budget_exhausted"
            run.stop_reason = f"{kind}:{exc.reason}"
        elif isinstance(exc, UnsafeEdit):
            kind = (
                "protection_failed" if stage in {"edits", "slow_document"} else "invalid_response"
            )
            run.stop_reason = f"{kind}:{stage}"
        else:
            kind = run.stop_reason = "incomplete_rollout"
        if attempts and "upstream_action" not in attempts[-1]:
            attempts[-1].update(decision=kind, gap=str(exc))
        log["interruption"] = {"kind": kind, "reason": str(exc), "round": run.current_round}
    else:
        best_origin = result["best_origin"]
        for key in ("best", "current"):
            version, _ = versions[result[key + "_origin"]]
            if skillopt_business.file_text(version.content[offset:]) != result.pop(key + "_content"):
                raise ValueError("SkillOpt 最终版本与站点记录不一致")
            result[key + "_version_id"] = version.id
        best_version = versions[best_origin][0]
        current = result["current_origin"]
        if current in metadata:
            info = metadata[current]
            info["final_validation_batch"] = result["final_validation_batch"]
            # Ordinary non-winners retain their historical scores. Slow documents
            # have no ordinary gate and still expose their final rollout as before.
            if not result["final_validation_reused"] and (
                current == best_origin or "upstream_action" not in info
            ):
                score(current)
        # With three empty slow updates the official final validation can promote
        # the working placeholder itself, even if no ordinary edit entered.
        if best_version.mutation_strategy == "skillopt_placeholder":
            record_candidate(best_origin, best_version, metadata[best_origin])
            score(best_origin)
            for batch in batches:
                if batch["origin"] == best_origin and batch["partition"] == "validation":
                    batch["candidate_id"] = metadata[best_origin]["candidate_id"]
        log.update(training_complete=True, upstream=result)
        run.stop_reason = "max_rounds_reached"
    selected = versions[best_origin][1]
    log["acceptance_eligible"] = log["training_complete"] and selected is not None
    return SearchOutcome(baseline.scores, candidates, selected, log)


async def run_skillopt(
    runner,
    db,
    run,
    plan,
    adapter,
    llm,
    start,
    train,
    validation,
    eval_config,
    definitions,
    budget,
    *,
    regression,
    minimum_improvement,
    require_usage,
    historical_replay=False,
    replay_strict_responses=False,
    report_protection=False,
    guide_edits=False,
    observe_second_round=False,
    official_gate=True,
    replay_reflection_seeds=(),
    archived_evidence=False,
    # Older benchmark replays pin the two pre-fix adapter policies explicitly.
    allow_upstream_append=True,
    protect_original_only=True,
    epochs=1,
    slow_samples=0,
    skill_aware=False,
    consolidate_threshold=0,
    legacy_appendix_protocol=False,
    archive_adapter=False,
    replay_native_v1=False,
    development_basis: DevelopmentBasis | None = None,
    minibatch_size: int | None = None,
    reserved_fingerprints=(),
):
    """Use site execution and grading for every rollout, including the selection set.

    The worker receives development feedback and selection scores only. It cannot
    select arbitrary IDs. The runner retains exclusive ownership of acceptance.
    """
    skill_aware = skill_aware or plan.skill_aware
    # Offline options only. max_rounds counts ordinary steps across all epochs.
    if (
        type(epochs) is not int
        or epochs < 1
        or run.max_rounds % epochs
        or type(slow_samples) is not int
        or not 0 <= slow_samples <= len(train)
        or (slow_samples and epochs < 2)
        or (
            epochs > 1
            and (
                historical_replay
                or archived_evidence
                or not official_gate
                or replay_reflection_seeds
            )
        )
    ):
        raise ValueError("SkillOpt 周期必须整分总轮数，慢更新仅支持多周期官方选稿和开发集内抽样")
    if (
        type(skill_aware) is not bool
        or type(consolidate_threshold) is not int
        or consolidate_threshold < 0
        or (consolidate_threshold and not skill_aware)
        or (
            skill_aware
            and (
                not official_gate
                or historical_replay
                or archived_evidence
                or replay_reflection_seeds
            )
        )
    ):
        raise ValueError("SAR 需要官方选稿，附录压缩阈值须为非负整数")
    # Historical traces pin their wire protocol. The website never sets these flags.
    native = not (
        archive_adapter
        or historical_replay
        or archived_evidence
        or replay_strict_responses
        or replay_reflection_seeds
        or not official_gate
    )
    use_current_protocol = native and not replay_native_v1
    gate_appendix = plan.skill_aware_gate_appendix
    if gate_appendix is not None and not (skill_aware and use_current_protocol):
        raise ValueError("附录联合验证只适用于官方 SAR 训练")
    schedule = None
    if plan.train_batch_size is not None:
        if not use_current_protocol or epochs != 1:
            raise ValueError("动态批次使用单周期官方训练，不能与旧回放或多周期混用")
        if len(train) > run.max_rounds * plan.train_batch_size:
            raise ValueError("最大轮数不足以覆盖全部开发题，请增加轮数或训练批大小")
        schedule = DevelopmentBatches(train, plan.train_batch_size)
    protocol = sar.ARCHIVED_NATIVE_PROTOCOL if replay_native_v1 else sar.NATIVE_PROTOCOL
    if skill_aware and not use_current_protocol:
        sar.verify_archived_start(start.content)
    scoped = skill_aware and (native or not legacy_appendix_protocol)
    if scoped and use_current_protocol:
        from skillopt.optimizer.appendix import has_appendix_field

        automatic = not has_appendix_field(start.content)
    else:
        automatic = scoped and not sar.regions(start.content).appendix
    steps_per_epoch = run.max_rounds // epochs
    slow_updates = []
    slow = previous_epoch = None
    attempts, batches, candidates = [], [], []

    def active():
        return slow if slow is not None else attempts[-1]

    audit_evidence = not (archived_evidence or historical_replay)
    rewriting = plan.skill_update_mode == "rewrite_from_suggestions"
    if rewriting and (
        not official_gate
        or not audit_evidence
        or replay_reflection_seeds
        or replay_strict_responses
    ):
        raise ValueError("全文重写只支持当前官方选稿，不能用于旧补丁协议")
    item_key = "revise_suggestions" if rewriting else "edits"
    if plan.failure_only and (not official_gate or not audit_evidence or replay_reflection_seeds):
        raise ValueError("Failure Only 不能改变历史训练协议")
    dev_failures = {}
    selected = None
    baseline = None
    pending = None
    version = start
    grader = load_grader(run.run_config["grader"])
    probes = None
    if plan.verify_suggestions:
        if not use_current_protocol:
            raise ValueError("历史回执不能用于未执行的建议试跑")
        blocked = {fingerprint(c.question) for c in validation}
        blocked.update(reserved_fingerprints)
        probes = ProposalTrials(
            run, plan, train, blocked, grader, adapter, llm, budget, require_usage
        )
    decision_evidence = probes is not None and probes.decision_evidence
    fixed_retained = None
    fixed_repairs = set()
    original_dev = current_dev = current_val = None
    approved = None
    feedback = None
    proposed = []
    if any(text not in start.content for text in plan.protected_text):
        raise ValueError("受保护的原文不在初始版本中")
    # Frozen replays must keep their original request bytes and trace structure.
    guide_edits = not native and guide_edits and audit_evidence and official_gate
    edit_limits = protection_guidance(start.content, plan.protected_text) if guide_edits else {}
    stop = None
    # Upstream reads initial.md in universal-newline mode. Restore the uploaded
    # document's line endings before comparing, executing or persisting versions.
    crlf = "\r\n" in start.content and "\n" not in start.content.replace("\r\n", "")

    async def evaluate(current, candidate, cases, partition, positions=None, *, site_feedback=None):
        rows = await runner._execute_against_cases(
            db,
            run,
            adapter,
            current,
            cases,
            label="SkillOpt 开发" if partition != "validation" else "SkillOpt 验证",
            budget=budget,
            require_usage=require_usage,
        )
        if len(rows) != len(cases) or any(row.is_error for row in rows):
            label = "开发" if partition != "validation" else "验证"
            raise IncompleteBatch(f"{label}题执行异常，作答不完整，不能据此判断修改效果")
        scores = await runner._score_executions(
            db,
            rows,
            eval_config,
            llm,
            cases,
            candidate_id=candidate.id if candidate else 0,
            metric_definitions=definitions,
            budget=budget,
        )
        values = [s.scores["accuracy"] for s in scores]
        batches.append(
            {
                "round": run.current_round,
                "candidate_id": candidate.id if candidate else None,
                "partition": partition,
                "case_ids": [c.id for c in cases],
                "scores": values,
                "execution_ids": [row.id for row in rows],
            }
        )
        if epochs > 1 or skill_aware:
            batches[-1]["version_id"] = current.id
        results = []
        failures = []
        checks = field_checks(grader, cases, rows)
        if site_feedback is not None:
            offset = run.run_config.get("skill_header_length", 0)
            facts = site_feedback.rows(
                current.content[offset:],
                cases,
                rows,
                scores,
                batch=len(batches) - 1 if partition == "train" else None,
            )
            for position, case, row, score in zip(positions, cases, rows, scores, strict=True):
                fact = facts[case.id]
                item = skillopt_trajectory(
                    position, fact, site_feedback.goal, run.task.artifact_type.value
                )
                if partition == "train" and not fact["passed"]:
                    failure = development_failure(grader, case, row, score, item["id"])
                    failure.update(
                        fail_reason=item["fail_reason"],
                        wrong_fields=[e["field"] for e in fact["errors"]],
                    )
                    failures.append(failure)
                results.append(item)
            if partition == "train":
                batches[-1]["failures"] = failures
            return Batch(scores, rows, checks, results)
        if partition == "train" and audit_evidence:
            batches[-1]["failures"] = failures
            key = current.id if skill_aware else (candidate.id if candidate else None)
            if not schedule:
                dev_failures[key] = failures
        for index, (case, row, score) in enumerate(zip(cases, rows, values, strict=True)):
            task_id = schedule.positions[case.id] if schedule and partition == "train" else index
            result = execution.score_row(task_id, score)
            if decision_evidence:
                result["soft"] = field_score(grader, case.expected_answer, checks[case.id], score)
            if positions is not None:
                result.update(id=str(positions[index]), predicted_answer=row.answer)
            if partition != "validation":
                if audit_evidence and not score:
                    fact = development_failure(grader, case, row, scores[index], result["id"])
                    failures.append(fact)
                    result["fail_reason"] = reflection_reason(
                        fact, case, development_basis if partition == "train" else None
                    )
                execution.add_trajectory(
                    result,
                    case.question,
                    row.answer,
                    case.expected_answer,
                    # The official formatter already includes the [user] turn.
                    # Use the task goal in its Task field, just like the study adapter.
                    description=(run.task.optimization_goal or "")
                    if plan.skillopt_profile == "official_defaults" else case.question,
                    kind=run.task.artifact_type.value,
                )
            results.append(result)
        if decision_evidence:
            batches[-1]["soft_scores"] = [r["soft"] for r in results]
        if schedule and partition == "train":
            dev_failures.update({f["execution_id"]: f for f in failures})
        return Batch(scores, rows, checks, results)

    if plan.skillopt_profile == "official_defaults":
        return await _run_site_defaults(
            runner,
            db,
            run,
            plan,
            llm,
            start,
            train,
            validation,
            budget,
            evaluate,
            batches,
            eval_config,
            regression,
            require_usage,
        )

    def focused(batch):
        return project(schedule.focus, batch) if schedule else batch

    async def compare_epochs(event):
        nonlocal slow
        positions = event["positions"]
        prior = event["partition"] == "rollout_prev"
        if (
            not slow_samples
            or not previous_epoch
            or pending
            or run.current_round % steps_per_epoch
            or len(positions) != slow_samples
            or any(type(i) is not int or not 0 <= i < len(train) for i in positions)
            or len(set(positions)) != slow_samples
        ):
            raise ValueError("跨周期对照只能使用同一批独立开发题")
        source, candidate = previous_epoch if prior else (version, selected)
        if event["content"] != source.content:
            raise ValueError("跨周期版本不一致")
        cases = [train[i] for i in positions]
        if prior:
            if slow is not None or run.current_round != (len(slow_updates) + 2) * steps_per_epoch:
                raise ValueError("跨周期顺序错误")
            slow = {
                "epoch": run.current_round // steps_per_epoch,
                "round": run.current_round,
                "previous_version_id": source.id,
                "parent_version_id": version.id,
                "parent_candidate_id": selected.id if selected else None,
                "calls": [],
                "positions": positions,
                "case_ids": [c.id for c in cases],
                "decision": "comparing",
            }
            slow_updates.append(slow)
            if budget.candidate_limit_reached():
                raise ResourceBudgetExhausted(budget.CANDIDATE_LIMIT)
            budget.require_batch(targets=2 * slow_samples, optimizer=1)
        elif not slow or positions != slow["positions"] or "rollout_curr" in slow:
            raise ValueError("跨周期样本未配对")
        batch = await evaluate(source, candidate, cases, event["partition"], positions)
        slow[event["partition"]] = [row.id for row in batch.rows]
        return batch.results

    def verify_native(content, stage):
        audit = {}
        check = sar.verify_archived_v1 if replay_native_v1 else sar.verify_native
        try:
            check(start.content, version.content, content, plan.protected_text, stage, audit)
        finally:
            if attempts and (skill_aware or (use_current_protocol and audit)):
                active().setdefault("appendix_checks", []).append(
                    {"stage": stage, "automatic": automatic, **audit}
                )

    def verify_document(reference, content):
        try:
            check_protected(reference, content, plan.protected_text)
        except UnsafeEdit:
            if report_protection:
                active()["protection"] = protection_diagnostic(
                    reference, content, plan.protected_text
                )
                if guide_edits:
                    active()["protection"]["change"] = contract_change(
                        reference, content, plan.protected_text
                    )
            raise

    def verify_sar(content, stage):
        audit = {"stage": stage, "automatic": automatic}
        if attempts:
            active().setdefault("appendix_checks", []).append(audit)
        body = sar.inspect_change(
            start.content, version.content, content, plan.protected_text, stage, audit
        )
        verify_document(start.content, body)

    def appendix_document(event):
        nonlocal version, current_dev, approved
        parent, content = event["parent"], event["content"]
        initial = event["kind"] == "initial"
        # On the new upstream path the flush transforms the *proposal*, not the
        # working version. Only the later official gate can advance the parent.
        staged = gate_appendix and not initial
        expected = approved if staged and approved is not None else version.content
        if pending or parent != expected or len(trace["appendix"]) != len(attempts):
            raise ValueError("SkillOpt 附录与实际工作稿不匹配")
        if initial:
            if baseline is not None or attempts:
                raise ValueError("SkillOpt 附录初始化与原稿不匹配")
        elif event["kind"] != "flush" or not attempts:
            raise ValueError("SkillOpt 附录阶段不匹配")
        if not use_current_protocol:
            sar.verify_archived_flush(parent, content, initial)
        if native:
            verify_native(content, event["kind"])
        elif scoped:
            verify_sar(content, event["kind"])
        else:
            verify_document(start.content, content)
        if staged:
            item = {
                "round": len(attempts),
                "parent_version_id": version.id,
                "before_gate": True,
                # A skipped step or cache hit keeps these two references.
                "version_id": version.id,
                "best_version_id": selected.artifact_version_id if selected else start.id,
                "notes_only": parent == version.content and content != parent,
                "body_sha256": hashlib.sha256(parent.encode()).hexdigest(),
                "candidate_sha256": hashlib.sha256(content.encode()).hexdigest(),
            }
            trace["appendix"].append(item)
            approved = content
            return True
        previous_id = version.id
        if content != parent:
            version = ArtifactVersion(
                artifact_id=start.artifact_id,
                version_label=f"v{run.id}.skillopt.appendix.{len(attempts)}",
                content=content,
                parent_version_id=previous_id,
                mutation_strategy="skillopt_appendix",
                change_summary="SkillOpt · 反思附录工作稿",
            )
            db.add(version)
            db.flush()
            current_dev = None
            approved = None
        # No gate here. Only the official selection event may change the best artifact.
        if not initial and content != parent:
            active()["appendix_version_id"] = version.id
        trace["appendix"].append(
            {
                "round": len(attempts),
                "parent_version_id": previous_id,
                "version_id": version.id,
                "best_version_id": selected.artifact_version_id if selected else start.id,
            }
        )
        return True

    def slow_document(event):
        nonlocal previous_epoch, version, current_dev, approved
        if not slow_samples or pending or event["parent"] != version.content:
            raise ValueError("慢更新父稿不一致")
        content = event["content"]
        if native:
            verify_native(content, event["kind"])
        else:
            verify_document(start.content, content)
        if (
            event["kind"] == "placeholder"
            and previous_epoch is None
            and run.current_round == steps_per_epoch
        ):
            # Native epoch 1 changes only the working copy, not the validation best.
            if content != version.content:
                version = ArtifactVersion(
                    artifact_id=start.artifact_id,
                    version_label=f"v{run.id}.skillopt.placeholder",
                    content=content,
                    parent_version_id=version.id,
                    mutation_strategy="skillopt_placeholder",
                    change_summary="SkillOpt · 首周期慢更新占位",
                )
                db.add(version)
                db.flush()
                current_dev = None
            previous_epoch = (version, selected)
            trace["placeholder_version_id"] = version.id
        elif event["kind"] == "proposal" and slow and slow["calls"]:
            approved = content
        else:
            raise ValueError("慢更新阶段不一致")
        return True

    async def rollout(event):
        nonlocal baseline, current_val, original_dev, current_dev, pending, stop, approved
        content = event["content"]
        partition = event["partition"]
        if baseline is None:
            if partition != "validation" or content != start.content:
                raise ValueError("SkillOpt 初始验证版本不匹配")
            run.phase = RunPhase.BASELINE
            baseline = current_val = await evaluate(start, None, validation, partition)
            return baseline.results
        if partition in {"rollout_prev", "rollout_curr"}:
            return await compare_epochs(event)
        if partition == "train":
            if slow:
                raise ValueError("慢更新尚未结束")
            if version.content != content or pending or len(attempts) >= run.max_rounds:
                raise ValueError("SkillOpt 开发父版或轮次不匹配")
            if not official_gate and attempts and attempts[-1]["decision"] == "skip_no_patches":
                stop = "no_supported_prompt_change"
                raise StopSearch
            if stop:
                raise StopSearch
            if schedule:
                schedule.advance(event.get("positions"), grader)
            else:
                budget.require_batch(targets=0 if current_dev else len(train))
            approved = None
            proposed.clear()
            budget.start_round()
            budget.record_round()
            run.current_round = len(attempts) + 1
            run.phase = RunPhase.FAILURE_ANALYSIS
            attempts.append(
                {
                    "round": run.current_round,
                    "parent_candidate_id": selected.id if selected else None,
                    "parent_version_id": version.id,
                    "decision": "skip_no_patches",
                    "calls": [],
                }
            )
            attempt = attempts[-1]
            if schedule:
                attempt["train_batch"] = schedule.trace["batches"][-1]
                if probes:
                    probes.focus_on(event["positions"])
                original_dev, current_dev = await schedule.prepare(
                    version, selected, current_dev, original_dev, evaluate, budget
                )
            elif current_dev is None:
                current_dev = await evaluate(version, selected, train, partition)
                if original_dev is None:
                    original_dev = current_dev
            if epochs > 1:
                attempt["epoch"] = (run.current_round - 1) // steps_per_epoch + 1
            if schedule and probes and plan.history_probes:
                selected_history = history_sample(
                    schedule, current_dev, original_dev, run.current_round
                )
                probes.set_history(selected_history, schedule.seen, current_dev, schedule.positions)
            current_batch = focused(current_dev)
            attempt["development_execution_ids"] = [r.id for r in current_batch.rows]
            if decision_evidence:
                if len(attempts) > 1:
                    seen = schedule.seen if schedule else train
                    attempt["repair_context"] = entry_evidence(
                        seen,
                        schedule.keys(seen) if schedule else [c.key for c in probes.pool],
                        current_dev,
                        schedule.retained if schedule else fixed_retained,
                        schedule.repairs if schedule else fixed_repairs,
                        attempts[-2].get("combination_review"),
                    )
                attempt["working_development"] = development_snapshot(
                    probes.development,
                    [r.answer for r in current_batch.rows],
                    [r.answer for r in focused(original_dev).rows],
                    grader,
                )
            if probes and len(attempts) > 1 and (review := attempts[-2].get("combination_review")):
                # SAR can change the working copy even after rejection. Use its
                # measured development batch, never assume the last proposal won.
                attempt["combination_feedback"] = {
                    "source_round": review["round"],
                    "working": recheck(
                        review, schedule.seen, current_dev, keys=schedule.keys(schedule.seen)
                    )
                    if schedule
                    else recheck(review, train, current_dev),
                    "sent_to": [],
                }
            if native:
                return current_batch.results
            if feedback:
                attempt["feedback_received"] = feedback
            if (
                not (observe_second_round and run.current_round == 2)
                and all(current_dev.values.values())
                and (historical_replay or all(current_val.values.values()))
            ):
                stop = (
                    "target_reached"
                    if all(current_val.values.values())
                    else "no_supported_prompt_change"
                )
                attempt["decision"] = stop
                if stop != "target_reached":
                    attempt["gap"] = "开发题均已通过，验证题仍有错误，缺少可用于改稿的开发错例"
                raise StopSearch
            pairs = development_pairs(train, current_dev, grader)
            attempt["pairs"] = pairs
            if historical_replay and not pairs:
                attempt["gap"] = "开发错例缺少相近的正确对照，无法确定应保留的行为"
                raise StopSearch
            return paired_results(train, current_dev, pairs)
        if (
            partition != "validation"
            or not attempts
            or pending
            or content != approved
            or (not use_current_protocol and not content.strip())
        ):
            raise ValueError("未经范围检查的 SkillOpt 验证请求")
        measured_cases = schedule.seen if schedule else train
        budget.require_batch(targets=len(measured_cases) + len(validation))
        budget.record_candidate()
        run.phase = RunPhase.CANDIDATE_EVALUATION
        strategy = (
            "skillopt_slow" if slow else "skillopt_rewrite" if rewriting else "skillopt_patch"
        )
        suffix = ".slow" if slow else ""
        proposal = ArtifactVersion(
            artifact_id=start.artifact_id,
            version_label=f"v{run.id}.skillopt.{run.current_round}{suffix}",
            content=content,
            parent_version_id=version.id,
            mutation_strategy=strategy,
            change_summary=f"SkillOpt · 第 {run.current_round} 轮{suffix}",
        )
        db.add(proposal)
        db.flush()
        candidate = Candidate(
            run_id=run.id,
            artifact_version_id=proposal.id,
            parent_candidate_id=selected.id if selected else None,
            round_number=run.current_round,
            mutation_strategy=strategy,
            status=CandidateStatus.EVALUATING,
        )
        db.add(candidate)
        db.flush()
        candidates.append(candidate)
        try:
            dev = await evaluate(proposal, candidate, measured_cases, "train")
            if probes and not slow and "verification" in active():
                await probes.merged(content, focused(dev))
                if schedule:
                    probes.compare_seen(
                        [schedule.positions[c.id] for c in measured_cases], current_dev, dev
                    )
            val = await evaluate(proposal, candidate, validation, partition)
            if probes and not slow and plan.repeat_mode != "off" and "verification" in active():
                positions = (
                    [schedule.positions[c.id] for c in measured_cases]
                    if schedule
                    else list(range(len(train)))
                )
                active()["repeat_measurement"] = await repeat_measurement(
                    probes,
                    run.current_round,
                    measured_cases,
                    positions,
                    version.content,
                    content,
                    current_dev,
                    dev,
                    schedule.repairs if schedule else fixed_repairs,
                )
        except (ResourceBudgetExhausted, IncompleteBatch, ProbeError) as exc:
            # The executor commits completed rows as it goes. Retain the edit
            # and mark it ineligible instead of leaving a live-looking candidate.
            candidate.status = CandidateStatus.FILTERED
            candidate.passed_constraints = False
            reason = (
                "budget_exhausted"
                if isinstance(exc, ResourceBudgetExhausted)
                else "execution_error"
            )
            candidate.scores = {"_rejection_reason": reason}
            active().update(candidate_id=candidate.id, decision=reason)
            db.commit()
            raise
        pending = (proposal, candidate, dev, val)
        return val.results

    async def chat(event):
        stage = event["stage"]
        if slow:
            if stage != "slow_update" or "pairs" not in slow or pending:
                raise ValueError("缺少配对记录或慢更新阶段不正确")
        elif (
            (
                stage not in {"analyst", "merge", "ranking", "lr_autonomous"}
                and not (rewriting and stage == "rewrite")
                and not (skill_aware and stage == "appendix_consolidate" and consolidate_threshold)
            )
            or not attempts
            or pending
        ):
            raise ValueError("SkillOpt 优化请求阶段异常")
        run.phase = RunPhase.REFLECTING if stage == "analyst" else RunPhase.MUTATING
        tag = "skillopt_" + stage
        context = {
            "goal": run.task.optimization_goal or "",
            "protected_fragments": plan.protected_text,
        }
        if native:
            context = {key: value for key, value in context.items() if value}
        else:
            context["previous_rejection"] = feedback
        system, user = event["system"], event["user"]
        if probes and probes.collecting and not slow and rewriting and stage == "rewrite":
            if context:
                user = json.dumps(context, ensure_ascii=False) + "\n\n" + user
            single = await probes.ask("rewrite", system, user)
            if not isinstance(single.get("new_skill"), str):
                return "{}"
            return json.dumps(single, ensure_ascii=False)
        if probes and not slow:
            # A single reflection batch can bypass Merge. In that case ranking
            # can still consult both the previous losses and the new trials.
            direct_rank = stage == "ranking" and not any(
                c["stage"] == "merge" for c in active()["calls"]
            )
            prior = active().get("combination_feedback")
            if decision_evidence and stage in {
                "analyst",
                "merge",
                "lr_autonomous",
                "ranking",
                "rewrite",
            }:
                # Keep the native rewrite prefix, including its exact selected items.
                user += "\n\n" + decision_context(
                    active(), stage, skill_aware, parent=version.content
                )
            if prior and (stage in {"analyst", "merge"} or direct_rank):
                note = render_feedback(attempts[-2]["combination_review"], prior["working"])
                user = note + "\n\n" + user
                prior["sent_to"].append(stage)
            if "verification" in active() and (stage == "merge" or direct_rank):
                user += "\n\n" + probes.merge_context(stage, system)
        if rewriting and stage == "rewrite":
            rewrite.check_payload(user, version.content.replace("\r\n", "\n"), active())
        if not native and rewriting and stage == "rewrite":
            context["managed_sections"] = (
                sar.GUIDANCE
                if automatic
                else "Keep all APPENDIX and SLOW_UPDATE marker blocks verbatim, including markers and contents. Do not create new blocks."
            )
        if not native and rewriting and skill_aware and stage == "analyst":
            # The generic SAR suffix still names patch.edits in the upstream release.
            context["response_schema"] = (
                "Use patch.revise_suggestions for body revisions (called patch.edits in the SAR note), with appendix_notes at top level."
            )
        if historical_replay:
            system = review_system(system, stage)
        if historical_replay or (context and stage in {"analyst", "rewrite"}):
            user = json.dumps({**context, **edit_limits}, ensure_ascii=False) + "\n\n" + user
        elif edit_limits and stage == "merge":
            limits = {"protected_fragments": plan.protected_text, **edit_limits}
            user = json.dumps(limits, ensure_ascii=False) + "\n\n" + user
        budget.record_call(tag)
        response = await llm.chat(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            tag=tag,
            response_format={"type": "json_object"},
        )
        budget.record_tokens(response.usage.total_tokens)
        budget.require_token_fit()
        if require_usage and not response.usage.total_tokens:
            raise ValueError("SkillOpt 优化模型没有返回 Token 用量，无法核算预算")
        call = {"stage": stage, "tokens": response.usage.total_tokens}
        active()["calls"].append(call)
        if rewriting:
            call.update(
                input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens
            )
        if native:
            _observe_native(call, response, active(), item_key, system, skill_aware)
            return response.content
        # The rest of this response adapter is pinned to archived request/response pairs.
        if stage == "rewrite":
            call["suggestion_count"] = len(active()["selected_suggestions"])
            call["input_verified"] = True
            if response.finish_reason != "stop":
                raise UnsafeEdit("SkillOpt 全文重写回复不完整")
            if (
                isinstance(response.parsed, dict)
                and "new_skill" in response.parsed
                and not isinstance(response.parsed["new_skill"], str)
            ):
                raise UnsafeEdit("SkillOpt new_skill 必须为正文字符串")
            issue = _response_issue(stage, response)
            if issue:
                call["response_issue"] = issue
            # The official rewriter parses the actual response and owns skip_no_rewrite.
            return response.content
        if guide_edits and stage == "analyst":
            if system.startswith("You are an expert failure-analysis"):
                call["source"] = "failure"
            elif system.startswith("You are an expert success-pattern"):
                call["source"] = "success"
            else:
                call["source"] = "unknown"
        if skill_aware and stage == "appendix_consolidate":
            # Native consolidation keeps the previous notes on unparseable output.
            return response.content
        if (
            skill_aware
            and stage == "analyst"
            and isinstance(response.parsed, dict)
            and response.finish_reason == "stop"
            and "patch" not in response.parsed
            and response.parsed.get("appendix_notes")
        ):
            return response.content
        if official_gate and audit_evidence and not replay_strict_responses:
            issue = _response_issue(stage, response, item_key)
            if issue:
                # reflect.py owns minibatch omission, clip.py owns ranking fallback.
                # Keep the original wire reply intact, including syntax errors.
                call["response_issue"] = issue
                return response.content
        data = response.parsed
        if response.finish_reason == "length" or not isinstance(data, dict):
            raise UnsafeEdit("优化模型的回复未能解析为完整的 JSON 对象")
        if stage == "slow_update":
            guidance = data.get("slow_update_content", "")
            if not isinstance(guidance, str) or "SLOW_UPDATE_" in guidance:
                raise UnsafeEdit("慢更新内容无效或包含保留标记")
            slow["reasoning"] = data.get("reasoning")
            return response.content
        if stage == "lr_autonomous":
            # Pass the reply through. Only SkillOpt interprets and bounds the count.
            return response.content
        payload = data.get("patch") if stage == "analyst" else data
        key = "selected_indices" if stage == "ranking" else item_key
        if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
            raise UnsafeEdit(f"SkillOpt {stage} 缺少有效的 {key}")
        if audit_evidence:
            if stage == "analyst":
                # Model claims are kept separate from executions and grader facts.
                call["reported_batch_size"] = data.get("batch_size")
                call["failure_summary"] = data.get("failure_summary", [])
            if stage == "ranking":
                call["requested_indices"] = data["selected_indices"]
            if isinstance(payload.get("reasoning"), str):
                call["reasoning"] = payload["reasoning"]
        if rewriting and stage != "ranking":
            items = payload[item_key]
            if any(
                not isinstance(v, dict)
                or not isinstance(v.get("instruction"), str)
                or not v["instruction"].strip()
                for v in items
            ):
                raise UnsafeEdit("SkillOpt 重写建议缺少有效的 instruction")
            call["proposals"] = items
            if stage == "analyst":
                if "batch_size" in data and type(data["batch_size"]) is not int:
                    raise UnsafeEdit("批次信息格式错误")
                if skill_aware:
                    call["appendix_notes"] = data.get("appendix_notes", [])
                if isinstance(payload.get("reasoning"), str):
                    active().setdefault("analysis", []).append(payload["reasoning"])
            if not items and isinstance(payload.get("reasoning"), str):
                active().setdefault("abstentions", []).append(payload["reasoning"])
            return response.content
        if stage != "ranking":
            if any(
                not isinstance(edit, dict)
                or any(not isinstance(edit.get(k, ""), str) for k in ("op", "target", "content"))
                for edit in payload["edits"]
            ):
                raise UnsafeEdit("SkillOpt 修改记录必须为对象，编辑操作、目标和内容须为文本")
            effective = []
            if guide_edits:
                call["proposals"] = payload["edits"]
            for edit in payload["edits"]:
                if edit.get("op") == "replace" and edit.get("target") == edit.get("content"):
                    attempts[-1].setdefault("ignored_noops", []).append(edit)
                else:
                    effective.append(edit)
            payload["edits"] = effective
            if stage == "analyst":
                if "batch_size" in data and type(data["batch_size"]) is not int:
                    raise UnsafeEdit("批次信息格式错误")
                if historical_replay:
                    proposed.extend(edit_identity(edit) for edit in payload["edits"])
                elif isinstance(payload.get("reasoning"), str):
                    attempts[-1].setdefault("analysis", []).append(payload["reasoning"])
            if not payload["edits"] and isinstance(payload.get("reasoning"), str):
                attempts[-1].setdefault("abstentions", []).append(payload["reasoning"])
        return json.dumps(data, ensure_ascii=False)

    def gate(event):
        nonlocal version, selected, current_val, current_dev, pending, stop, feedback
        nonlocal fixed_retained
        if event["step"] != run.current_round or event["parent"] != version.content:
            raise ValueError("SkillOpt 版本链不一致")
        attempt = active()
        if gate_appendix and not slow:
            item = trace["appendix"][-1]
            if (
                item["round"] != run.current_round
                or event["content"] != approved
                or item["candidate_sha256"] != hashlib.sha256(event["content"].encode()).hexdigest()
            ):
                raise ValueError("SkillOpt 联合验证候选不一致")
            item["official_action"] = event["action"]
        attempt["upstream_action"] = event["action"]
        if pending is None:
            # Official selection cache hit. A previously vetoed edit cannot
            # bypass the site gate by being generated a second time.
            attempt["decision"] = (
                "duplicate" if event["content"] != version.content else "unchanged"
            )
            # Reusing a cached score consumes this step. The official trainer
            # can still explore a different edit on the next step.
            if not official_gate:
                stop = "no_supported_prompt_change"
            return False
        proposal, candidate, dev, val = pending
        scores = val.scores
        pending = None
        values = {s.test_case_id: s.scores["accuracy"] for s in scores}
        score = sum(values.values()) / len(values)
        execution.verify_gate(event, proposal.content, score)
        constraints, reasons = runner._evaluate_constraints(scores, eval_config, run.run_config)
        violations = []
        for reference in [baseline] if baseline is current_val else [baseline, current_val]:
            passed, errors = RegressionChecker.check_regression(
                runner._raw_scores_by_case(reference.scores, {"accuracy"}),
                runner._raw_scores_by_case(scores, {"accuracy"}),
                metric_directions={"accuracy": eval_config.metrics[0].direction},
                **regression,
            )
            if not passed:
                violations.extend(errors)
        previous = current_val.values
        development = dev.compare(current_dev)
        validation_delta = val.compare(current_val)
        attempt.update(
            development=development,
            validation=validation_delta,
            from_original={
                "development": dev.compare(original_dev),
                "validation": val.compare(baseline),
            },
        )
        if skill_aware:
            # The trainer injects the empty field before it first asks for development
            # answers. Do not mislabel this comparison as a run of the raw upload.
            attempt["from_initial_working_development"] = attempt["from_original"].pop(
                "development"
            )
            attempt["validation_reference_version_id"] = (
                selected.artifact_version_id if selected else start.id
            )
        fixed = validation_delta["fixed"]
        regressed = validation_delta["regressed"]
        for split, changes in (("开发", development), ("验证", validation_delta)):
            for row in changes["lost_checks"]:
                violations.append(f"{split}题 {row['case_id']} 丢失已通过的检查 {row['fields']}")
        if development["regressed"]:
            violations.append(f"开发题退化 {development['regressed']}")
        cited = set()
        if historical_replay:
            cited = {
                attempt["pairs"][e["diagnosis"]["failure"]]["failure_id"] for e in attempt["edits"]
            }
        measured_cases = schedule.seen if schedule else train
        keys = schedule.keys(measured_cases) if schedule else None
        examples = development_feedback(measured_cases, current_dev, dev, development, keys=keys)
        candidate.composite_score = score
        candidate.passed_constraints = constraints
        candidate.regression_passed = not violations and not regressed
        if official_gate:
            # Report the site checks without overriding SkillOpt.
            # The worker uses the actual upstream GateResult for its next step.
            attempt["site_regression_passed"] = candidate.regression_passed
            decision = (
                "accepted"
                if event["action"] in {"accept", "accept_new_best"}
                else "insufficient_gain"
            )
        elif not constraints:
            decision = "constraints"
        elif not candidate.regression_passed:
            decision = "regression"
        elif not cited.issubset(development["fixed"]):
            decision = "unconfirmed_diagnosis"
        elif event["action"] not in {"accept", "accept_new_best"} or (
            score <= sum(previous.values()) / len(previous) + minimum_improvement
        ):
            decision = "insufficient_gain"
        else:
            decision = "accepted"
        if schedule:
            attempt["batch_development"] = focused(dev).compare(focused(current_dev))
            schedule.record(attempt, current_dev, original_dev, dev, decision == "accepted")
        elif decision_evidence and decision == "accepted":
            fields = {
                c.id: {f for f in _checks(grader, c.expected_answer) if "#" not in f} for c in train
            }
            fixed_repairs.update(gained(original_dev, dev, fields))
            if fixed_retained is not None:
                fixed_repairs.update(gained(fixed_retained, dev, fields))
            fixed_retained = dev
        if decision == "accepted":
            version, selected, current_dev, current_val = proposal, candidate, dev, val
            if (
                not native
                and all(dev.values.values())
                and all(val.values.values())
                and not (observe_second_round and run.current_round == 1)
            ):
                stop = "target_reached"
        accepted = decision == "accepted"
        if gate_appendix and not slow:
            trace["appendix"][-1].update(
                candidate_version_id=proposal.id,
                version_id=version.id,
                best_version_id=selected.artifact_version_id if selected else start.id,
            )
        if probes and not slow and "verification" in attempt:
            attempt["combination_review"] = review_combination(
                attempt, examples, accepted, grader, measured_cases, dev, keys=keys
            )
            if plan.repeat_mode == "feedback" and "repeat_measurement" in attempt:
                attempt["combination_review"]["repeated_development"] = compact_repeats(
                    attempt["repeat_measurement"]
                )
            if decision_evidence and attempt["verification"].get("pool_complete"):
                attempt["combination_review"]["selected_trials"] = selected_outcomes(
                    attempt, proposal.content
                )
            if "combination_feedback" in attempt:
                attempt["combination_feedback"]["candidate"] = recheck(
                    attempts[-2]["combination_review"], measured_cases, dev, keys=keys
                )
        # Never feed validation details, references, scores or case IDs to the model.
        feedback = None
        if not accepted and not official_gate:
            feedback = {
                "round": run.current_round,
                "selection": "rejected",
                "counterexamples": examples,
                "unfixed_development": [
                    f"D{i + 1}"
                    for i, c in enumerate(train)
                    if c.id in cited and c.id not in development["fixed"]
                ],
            }
            attempt["feedback_sent_next"] = feedback
        candidate.status = CandidateStatus.PASSED if accepted else CandidateStatus.FILTERED
        candidate.scores = {
            "accuracy": score,
            "_raw": {"accuracy": score},
            "_validation": values,
            "_constraint_violations": reasons,
            "_regression_violations": violations,
            "_rejection_reason": None if accepted else decision,
        }
        attempt.update(
            candidate_id=candidate.id, decision=decision, fixed=fixed, regressed=regressed
        )
        db.commit()
        return accepted

    stage = None

    async def handle(event):
        nonlocal approved, stop, previous_epoch, slow, stage
        stage = event["event"]
        if stage == "appendix":
            stage = "appendix_" + event["kind"]
        elif stage == "chat":
            stage = event["stage"]
        elif stage == "rollout":
            stage = event["partition"]
        if crlf and event["event"] in {
            "rollout",
            "gate",
            "edits",
            "rewrite_result",
            "slow_document",
            "appendix",
            "probe_start",
            "probe_item",
            "pool_start",
            "pool_item",
        }:
            for field in ("content", "parent"):
                if isinstance(event.get(field), str):
                    event[field] = event[field].replace("\r\n", "\n").replace("\n", "\r\n")
        if stage in {"pool_start", "pool_item", "pool_done"}:
            if (
                not decision_evidence
                or slow
                or pending
                or not attempts
                or not active().get("verification", {}).get("complete")
            ):
                raise ValueError("合并建议缺少本轮开发试跑")
            if stage == "pool_start":
                if event["parent"] != version.content or "pool_trials" in probes.record:
                    raise ValueError("合并建议父稿不匹配或重复试跑")
                return probes.prepare_pool(event["pool"])
            if not probes.collecting:
                raise ValueError("尚未开始合并建议试跑")
            if stage == "pool_item":
                await probes.pool_probe(start.content, event["index"], event["content"])
            else:
                probes.finish_pool()
            return True
        if stage in {"probe_start", "probe_item", "probe_done"}:
            if not probes or slow or pending or not attempts or current_dev is None:
                raise ValueError("建议试跑阶段异常")
            if stage == "probe_start":
                if event["parent"] != version.content or "verification" in active():
                    raise ValueError("试跑父稿不匹配")
                await probes.begin(active(), version.content, focused(current_dev), event["count"])
            elif not probes.collecting:
                raise ValueError("未开始建议试跑")
            elif stage == "probe_item":
                await probes.probe(start.content, event["item"], event["sources"], event["content"])
            else:
                probes.finish()
            return True
        if event["event"] == "slow_pairs" and slow and "rollout_curr" in slow:
            # Record the actual categories the official optimizer consumed.
            pairs = event["pairs"]
            if sorted(i for i, _ in pairs) != sorted(slow["positions"]):
                raise ValueError("慢更新使用的开发样本不匹配")
            slow["pairs"] = [
                {"case_id": train[i].id, "category": category} for i, category in pairs
            ]
            return True
        if event["event"] == "slow_empty" and slow and not pending:
            slow["decision"] = "no_content"
            previous_epoch = (version, selected)
            slow = approved = None
            return True
        if event["event"] == "appendix" and skill_aware:
            return appendix_document(event)
        if event["event"] == "slow_document":
            return slow_document(event)
        if event["event"] == "rollout":
            return await rollout(event)
        if event["event"] == "chat":
            return await chat(event)
        if event["event"] == "history" and audit_evidence:
            prior = attempts[event["step"] - 1]
            prior["history_audit"] = history_audit(
                [dev_failures[i] for i in prior["development_execution_ids"] if i in dev_failures]
                if schedule
                else dev_failures[
                    prior["parent_version_id" if skill_aware else "parent_candidate_id"]
                ],
                event["patterns"],
                prior["calls"],
            )
            return True
        if event["event"] == "lr_decision" and attempts and not pending and not historical_replay:
            decision = event["decision"]
            attempt = attempts[-1]
            attempt["lr_decision"] = decision
            attempt["merged_suggestions" if rewriting else "merged_edits"] = event["pool"]
            if native or guide_edits or rewriting:
                match = rewrite.matches if rewriting else exact_pool_matches
                for call in attempt["calls"]:
                    if "proposals" in call:
                        call["exact_pool_matches"] = match(call["proposals"], event["pool"])
            if not native and decision["fallback"] and not rewriting:
                raise UnsafeEdit("SkillOpt 未得到有效的自主决策，保留父稿")
            if decision["learning_rate"] == 0 and not official_gate:
                # Upstream rank_and_select may still request an index for L=0.
                # Respect the controller's zero without ranking or re-evaluating.
                attempt.update(decision="autonomous_zero", edits=[], edit_statuses=[])
                stop = "no_supported_prompt_change"
                raise StopSearch
            return True
        if event["event"] == "rewrite_selection" and rewriting and attempts and not pending:
            rewrite.selection(attempts[-1], event)
            return True
        if event["event"] == "rewrite_result" and rewriting and attempts and not pending:
            attempt = attempts[-1]
            if event["parent"] != version.content or "selected_suggestions" not in attempt:
                raise ValueError("SkillOpt 全文重写父稿不一致")
            content = event["content"]
            attempt["rewrite"] = rewrite.summary(version.content, event)
            if content is None:
                attempt.update(
                    decision="skip_no_rewrite",
                    gap="全文重写未返回可用正文"
                    if attempt["selected_suggestions"]
                    else "官方未选中重写建议",
                )
                return True
            if not any(c["stage"] == "rewrite" for c in attempt["calls"]):
                raise ValueError("缺少 SkillOpt 重写调用")
            if native:
                verify_native(content, "rewrite")
                approved = content
                return True
            if scoped:
                verify_sar(content, "rewrite")
                approved = content
                return True
            try:
                verify_document(start.content, content)
                rewrite.check_regions(version.content, content)
            except UnsafeEdit as exc:
                attempt.update(decision="unsafe_edit", gap=str(exc))
                stop = "no_supported_prompt_change"
                raise StopSearch from exc
            approved = content
            return True
        if event["event"] == "edits" and not rewriting and attempts and not pending:
            attempt = attempts[-1]
            attempt.update(edit_statuses=event["statuses"], edits=event["edits"])
            if audit_evidence:
                ranked = any(c["stage"] == "ranking" for c in attempt["calls"])
                attempt["ranking"] = {
                    "mode": (
                        "not_required"
                        if not ranked
                        else "ranked"
                        if event["ranking_details"]
                        else "fallback"
                    ),
                    "details": event["ranking_details"],
                    "selected_indices": event["selected_indices"],
                }
            if native:
                attempt["reasoning"] = event["reasoning"]
                verify_native(event["content"], "patch")
                approved = event["content"]
                return True
            try:
                if historical_replay:
                    check_patch(
                        version.content.replace("\r\n", "\n"),
                        event["content"].replace("\r\n", "\n"),
                        event["edits"],
                        attempt["pairs"],
                        plan.protected_text,
                        feedback,
                        proposed,
                    )
                else:
                    attempt["reasoning"] = event["reasoning"]
                    if "lr_decision" not in attempt:
                        raise ValueError("缺少 SkillOpt 自主决策记录")
                    # Keep the actual upstream patch and status for audit, but do
                    # not evaluate ambiguous first-match updates on the site.
                    parent = version.content.replace("\r\n", "\n")
                    for edit in event["edits"]:
                        target = edit.get("target")
                        if (
                            edit.get("op") != "append"
                            and target
                            and parent.find(target) != parent.rfind(target)
                        ):
                            raise UnsafeEdit("引用的目标在父稿中有多处匹配")
                    if not (official_gate and allow_upstream_append) and any(
                        "fallback" in status for status in event["statuses"]
                    ):
                        raise UnsafeEdit("找不到插入位置，拒绝把定位失败的内容改为文末追加")
                    # A rule appended after the output section is still editable.
                    # Only the upload defines the invariant contract, even when
                    # subsequent rounds inherit an official candidate.
                    reference = (
                        start.content
                        if official_gate and protect_original_only
                        else version.content
                    )
                    if scoped:
                        verify_sar(event["content"], "patch")
                    else:
                        verify_document(reference, event["content"])
            except UnsafeEdit as exc:
                if scoped:
                    raise
                attempt.update(decision="unsafe_edit", gap=str(exc))
                stop = "no_supported_prompt_change"
                raise StopSearch from exc
            approved = event["content"]
            return True
        if event["event"] == "gate":
            accepted = gate(event)
            if slow:
                previous_epoch = (version, selected)
                slow = approved = None
            return accepted
        raise ValueError("SkillOpt 未知请求")

    job = {
        "profile": "legacy",
        "audit_evidence": audit_evidence,
        "official_gate": official_gate,
        "historical_replay": historical_replay,
        "replay_reflection_seeds": replay_reflection_seeds,
    }
    trace = {
        "trainer": "skillopt.engine.trainer.ReflACTTrainer",
        "review_protocol": "paired_patch_v1" if historical_replay else "autonomous_patch_v2",
        "attempts": attempts,
        "batches": batches,
    }
    if schedule:
        job["train_batch_size"] = schedule.size
        trace["dataloader"] = schedule.trace
    if probes:
        job["verify_suggestions"] = True
        trace["proposal_verification"] = probes.trace
        if plan.repeat_mode != "off" or plan.history_probes:
            trace.update(
                repeat_mode=plan.repeat_mode,
                history_probes=plan.history_probes,
                skill_update_mode=plan.skill_update_mode,
            )
        if decision_evidence:
            job["decision_evidence"] = True
            trace["decision_evidence"] = "development_v2"
    if plan.skillopt_prompt_profile != "official":
        job["skillopt_prompt_profile"] = trace["skillopt_prompt_profile"] = (
            plan.skillopt_prompt_profile
        )
    if rewriting:
        job["skill_update_mode"] = plan.skill_update_mode
        trace.update(
            skill_update_mode=plan.skill_update_mode, review_protocol="rewrite_from_suggestions_v1"
        )
    if skill_aware:
        job.update(skill_aware=True, consolidate_threshold=consolidate_threshold)
        trace.update(skill_aware=True, consolidate_threshold=consolidate_threshold, appendix=[])
        if gate_appendix is not None:
            job["skill_aware_gate_appendix"] = trace["skill_aware_gate_appendix"] = gate_appendix
            trace["upstream_revision"] = runtime.REVISION
    if scoped:
        trace["appendix_protocol"] = protocol if native else sar.PROTOCOL
    if epochs > 1:
        job.update(
            epochs=epochs,
            slow_samples=slow_samples,
            development=[{"id": str(i), "question": c.question} for i, c in enumerate(train)]
            if slow_samples
            else [],
        )
        trace.update(
            epochs=epochs,
            steps_per_epoch=steps_per_epoch,
            slow_samples=slow_samples,
            slow_updates=slow_updates,
        )
    if official_gate:
        trace["selection"] = "skillopt.evaluate_gate:hard"
    if native:
        trace.update(adapter_protocol=protocol, edit_guidance="explicit_only")
    elif guide_edits:
        trace["edit_guidance"] = "original_contract_v1"
    if minibatch_size is not None:
        if type(minibatch_size) is not int or minibatch_size < 1:
            raise ValueError("SkillOpt 反思批大小必须为正整数")
        job["minibatch_size"] = trace["minibatch_size"] = minibatch_size
    if plan.failure_only:
        job["failure_only"] = True
        trace["failure_only"] = True
    if audit_evidence:
        trace["evidence_version"] = 1

    def interrupted(kind, reason):
        # A site interruption may happen *after* the native gate, even on acceptance.
        # Preserve the native action, candidate and parent. Never invent an action.
        info = {
            "kind": kind,
            "stage": stage,
            "reason": reason,
            "round": len(attempts),
            "working_version_id": version.id,
            "best_version_id": selected.artifact_version_id if selected else start.id,
            "official_action": active().get("upstream_action") if attempts else None,
        }
        trace["interruption"] = info
        if attempts:
            active()["interruption"] = info

    try:
        result = await execution.execute(
            execution.SkillOpt(
                prompt=start.content,
                train=[c.id for c in train],
                validation=[c.id for c in validation],
                seed=run.run_config.get("optimizer_seed") or 0,
                rounds=run.max_rounds,
                handle=handle,
                options=job,
                worker=_train,
            )
        )
    except (IncompleteBatch, ProbeError) as exc:
        if baseline is None:
            raise
        if native or scoped:
            interrupted("incomplete_rollout", str(exc))
        if not (native or scoped) or "upstream_action" not in active():
            active().update(decision="execution_error", gap=str(exc))
        stop = "incomplete_rollout"
    except UnsafeEdit as exc:
        if native or scoped:
            if baseline is None:
                raise
            protection = stage in {"edits", "rewrite_result", "appendix_flush", "slow_document"}
            kind = "protection_failed" if protection else "invalid_response"
            interrupted(kind, str(exc))
            if attempts and "upstream_action" not in active():
                active().update(decision="unsafe_edit" if protection else kind, gap=str(exc))
            stop = f"{kind}:{stage}"
        else:
            active().update(
                decision="unsafe_edit" if "protection" in active() else "invalid_response",
                gap=str(exc),
            )
            stop = "no_supported_prompt_change"
    except StopSearch:
        pass
    except ResourceBudgetExhausted as exc:
        if baseline is None:
            raise
        stop = f"budget_exhausted:{exc.reason}"
        if native or scoped:
            interrupted("budget_exhausted", exc.reason)
        if slow or (attempts and attempts[-1]["decision"] == "skip_no_patches"):
            active()["decision"] = "budget_exhausted"
    else:
        if schedule and len(schedule.seen) != len(train):
            raise ValueError("SkillOpt 未覆盖全部开发题")
        if (
            pending
            or slow is not None
            or result["steps"] != len(attempts)
            or result["best"] != (selected.round_number if selected else 0)
        ):
            raise ValueError("SkillOpt 训练结果与原站记录不一致")
        if skill_aware and len(trace["appendix"]) != len(attempts) + 1:
            raise ValueError("SkillOpt 附录记录不完整")
        if epochs > 1 or skill_aware:
            best = selected.artifact_version if selected else start
            for key, artifact in (("best", best), ("current", version)):
                if result.pop(key + "_content") != artifact.content.replace("\r\n", "\n"):
                    raise ValueError(f"SkillOpt {key} 正文与版本记录不一致")
                result[key + "_version_id"] = artifact.id
        trace["upstream"] = result
    if not baseline:
        raise ValueError("SkillOpt 缺少原稿验证记录")
    # A malformed reply is not a voluntary abstention. Surface it even when
    # another minibatch returned a normal explanation for making no edits.
    for attempt in attempts:
        if attempt["decision"] in {"skip_no_patches", "skip_no_rewrite"}:
            issues = [
                _describe_issue(c["response_issue"])
                for c in attempt["calls"]
                if "response_issue" in c
            ]
            if issues:
                attempt["gap"] = "；".join(issues + attempt.get("abstentions", []))
    if attempts and not slow_updates and attempts[-1]["decision"] == "skip_no_patches":
        stop = stop or "no_supported_prompt_change"
        if attempts[-1].get("appendix_version_id"):
            attempts[-1].setdefault("gap", "仅更新工作稿附录，本步没有正文候选参与选稿")
        if attempts[-1].get("ignored_noops"):
            attempts[-1].setdefault("gap", "改写器把原文原样替换，没有提出有效修改")
        attempts[-1].setdefault(
            "gap",
            "；".join(attempts[-1].get("abstentions", [])) or "改写器未提供有依据的修改或具体解释",
        )
    if native or rewriting or scoped:
        # Keep the official winner in the trace. Failed or partial searches cannot
        # consume held-out questions, even when an earlier round was accepted.
        trace["training_complete"] = not (
            "interruption" in trace
            or (stop or "").startswith("budget_exhausted:")
            or stop == "incomplete_rollout"
            or any(
                a["decision"] in {"invalid_response", "unsafe_edit"}
                for a in attempts + slow_updates
            )
        )
    if rewriting:
        calls = [c for a in attempts for c in a["calls"] if c["stage"] == "rewrite"]
        trace["rewrite_usage"] = {
            "calls": len(calls),
            **{k: sum(c[k] for c in calls) for k in ("input_tokens", "output_tokens", "tokens")},
        }
        if attempts and attempts[-1]["decision"] == "skip_no_rewrite":
            stop = stop or "no_supported_prompt_change"
    if native or scoped:
        trace["acceptance_eligible"] = trace["training_complete"] and selected is not None
    if (native or guide_edits) and not slow_updates:
        trace["proposal_summary"] = proposal_summary(
            attempts, batches, failure_only=plan.failure_only
        )
        if schedule:
            schedule.finish(attempts)
            # Fixed-set error_history treats an unobserved case as correct.
            trace["proposal_summary"]["development"] = None
    if schedule and not stop and len(attempts) < run.max_rounds:
        stop = "epoch_complete"
    run.stop_reason = stop or "max_rounds_reached"
    return SearchOutcome(baseline.scores, candidates, selected, trace)


class StopSearch(Exception):
    """Stop before spending more calls when there is no further supported edit."""


class IncompleteBatch(ValueError):
    """A technical failure must not become evidence for a rewrite."""
