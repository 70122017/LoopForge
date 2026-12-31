"""Bridge the general GEPA adapter to LoopRunner's executors and storage."""

from dataclasses import dataclass
from hashlib import sha256

from apps.api.app.models import ArtifactVersion, Candidate, CandidateStatus, RunPhase
from packages.evaluation.comparison import fingerprint
from packages.evaluation.iteration_report import three_version
from packages.evaluation.judge import RegressionChecker
from packages.evaluation.metrics import ScoredExecution
from packages.loop_core.llm_client import completion_error
from packages.optimizers import execution
from packages.optimizers.iteration_search import gepa_development, reflection_reference
from packages.optimizers.official_gepa import BATCH_PROTOCOL
from packages.optimizers.reflection import PAIRING_PROTOCOL
from packages.optimizers.site_feedback import SiteFeedback


@dataclass
class SearchOutcome:
    baseline: list[ScoredExecution]
    candidates: list[Candidate]
    selected: Candidate | None
    trace: dict


def assessed_attempts(search, start, candidates, locked, questions):
    """Project GEPA's actual parent indices onto the already scored site pair."""
    versions = {c.id: c.artifact_version for c in candidates}
    pool = {0: start}
    seed = fingerprint(start.content)
    pair = (locked or {}).get("site_panels")
    panels = dict(pair) if pair and all(pair) and pair[0][0] != pair[1][0] else {}
    rows = []
    for step in search["attempts"]:
        parent = pool[step["parent_index"]]
        draft = versions[step["candidate_id"]] if "candidate_id" in step else None
        if draft is not None and draft.parent_version_id != parent.id:
            raise ValueError("GEPA proposal parent mismatch")
        if step["pool_index"] is not None:
            pool[step["pool_index"]] = draft
        attribution = three_version(
            panels,
            seed,
            fingerprint(parent.content),
            fingerprint(draft.content) if draft else None,
            None,
            questions=questions,
            repeats=1,
        )
        rows.append({**step, "attribution": attribution})
    return rows


def _usage(budget):
    calls = budget.state.calls
    return {
        "target_calls": calls.get("target", 0),
        "optimizer_calls": sum(calls.values()) - calls.get("target", 0),
        "units": budget.state.tokens_used,
    }


def _first_proposal(start, step, candidate, selected, usage):
    """Freeze only the decision available at this prefix, never the final winner."""
    reason = "accepted"
    if candidate is None:
        reason = "no_proposal"
    elif step.accepted_index is None:
        reason = "batch_rejected"
    elif not candidate.passed_constraints:
        reason = "constraints"
    elif not candidate.regression_passed:
        reason = "regression"
    elif selected is None:
        reason = "insufficient_gain"
    delivered = selected.artifact_version if selected is not None else start
    return {
        "round": step.number if step else None,
        "candidate_id": candidate.id if candidate else None,
        "proposal_sha256": sha256(step.proposal.encode()).hexdigest() if step else None,
        "delivered_id": selected.id if selected else None,
        "delivered_sha256": sha256(delivered.content.encode()).hexdigest(),
        "reason": reason,
        "usage": usage,
    }


async def run_official(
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
):
    """Only the owner event loop touches ORM objects, even during sync GEPA calls."""
    cases = {case.id: case for case in train + validation}
    pool = {0: (start, None)}
    proposals = {}
    val_scores = {}
    validation_batches = {}
    batches = []
    round_usage = {}
    seed = run.run_config.get("optimizer_seed") or 0
    goal = run.task.optimization_goal or ""
    business = run.run_config.get("business_iteration")
    feedback = SiteFeedback(run, train, start.content) if business is not None else None
    response_limit = (business or {}).get("api", {}).get("max_tokens", 1024)
    train_ids = {c.id for c in train}
    development_cache = {}
    parent_batches = {}
    previous_parent = None

    def parent_cached(content):
        # Called from the upstream worker too. Read only frozen run settings
        # and the completed batch index, never the ORM rows in the panel.
        remaining = budget.remaining_tokens()
        return content in development_cache and (remaining is None or remaining >= response_limit)

    async def rollout(version, candidate, subset, training):
        rows = await runner._execute_against_cases(
            db,
            run,
            adapter,
            version,
            subset,
            label="GEPA 开发" if training else "GEPA 验证",
            budget=budget,
            require_usage=require_usage,
        )
        scored = await runner._score_executions(
            db,
            rows,
            eval_config,
            llm,
            subset,
            candidate_id=candidate.id if candidate else 0,
            metric_definitions=definitions,
            budget=budget,
        )
        incomplete = feedback and any(
            s.accuracy_observation is None or s.accuracy_observation.status != "scored"
            for s in scored
        )
        if len(scored) != len(subset) or any(r.is_error for r in rows) or incomplete:
            raise ValueError("GEPA 批次作答不完整，停止搜索，不采用残缺评分")
        return rows, scored

    async def evaluate(attempt, content, ids, training):
        nonlocal previous_parent
        version, candidate = pool[attempt.parent if attempt else 0]
        if attempt and attempt.proposal is not None:
            if attempt.number not in proposals:
                if not content.strip() or content != attempt.proposal:
                    raise ValueError("GEPA returned an empty or inconsistent proposal")
                strategy = f"gepa_{plan.selection}"
                version = ArtifactVersion(
                    artifact_id=start.artifact_id,
                    version_label=f"v{run.id}.gepa.{attempt.number}",
                    parent_version_id=version.id,
                    content=content,
                    mutation_strategy=strategy,
                    change_summary=f"GEPA · {plan.selection} · 第 {attempt.number} 轮",
                )
                db.add(version)
                db.flush()
                candidate = Candidate(
                    run_id=run.id,
                    artifact_version_id=version.id,
                    parent_candidate_id=candidate.id if candidate else None,
                    round_number=attempt.number,
                    mutation_strategy=strategy,
                    status=CandidateStatus.EVALUATING,
                )
                db.add(candidate)
                db.flush()
                proposals[attempt.number] = (version, candidate)
                budget.record_candidate()
            version, candidate = proposals[attempt.number]
        if content != version.content:
            raise ValueError("GEPA program/parent mismatch")
        if attempt and run.current_round != attempt.number:
            budget.start_round()
            run.current_round = attempt.number
            budget.record_round()
        run.phase = RunPhase.CANDIDATE_EVALUATION if attempt else RunPhase.BASELINE
        subset = [cases[i] for i in ids]
        index = len(batches)
        evidence = {}
        if feedback and training:
            if len(ids) != len(train_ids) or set(ids) != train_ids:
                raise ValueError("GEPA 开发反馈需要完整的开发分区")
            # In a frozen run only the body changes. Reuse the same development
            # answers in the sampler's new order. A tightening response limit
            # changes the request, so bypass reuse when it could apply.
            cached = development_cache[content] if parent_cached(content) else None
            if cached is None:
                rows, scored = await rollout(version, candidate, subset, True)
                panel = {
                    row.test_case_id: (row, score) for row, score in zip(rows, scored, strict=True)
                }
                development_cache[content] = index, panel
            else:
                source, panel = cached
                rows, scored = zip(*(panel[i] for i in ids), strict=True)
                evidence["source_batch"] = source
            evidence.update(body_sha=fingerprint(content), cached_answers=len(ids) if cached else 0)
        else:
            rows, scored = await rollout(version, candidate, subset, training)
        scores = [s.scores["accuracy"] for s in scored]
        # A round can finish after the parent, child, or full validation batch.
        round_usage[attempt.number if attempt else 0] = _usage(budget)
        batches.append(
            {
                "round": attempt.number if attempt else 0,
                "candidate_id": candidate.id if candidate else None,
                "partition": "train" if training else "validation",
                "case_ids": ids,
                "scores": scores,
                "execution_ids": [row.id for row in rows],
                **evidence,
            }
        )
        if feedback and training:
            parent = attempt.proposal is None
            if parent:
                if previous_parent and previous_parent.accepted_index == 1:
                    feedback.admit(previous_parent.number, previous_parent.proposal)
                previous_parent = attempt
                parent_batches[attempt.number] = index
            facts = feedback.rows(content, subset, rows, scored, batch=index if parent else None)
            return gepa_development(facts, parent=attempt if parent else None)
        if not training:
            val_scores[version.id] = scored
            validation_batches[version.id] = index
            if candidate:
                # A full validation pass follows selection. With one proposal
                # per iteration the next pool index is unambiguous.
                pool[len(pool)] = (version, candidate)
        return [row.answer for row in rows], scores

    async def reflect(messages, attempt):
        run.phase = RunPhase.REFLECTING
        db.commit()
        budget.record_call("gepa_reflect")
        # Lane records the GEPA prompt before the transport wraps it as a user turn.
        request_sha = fingerprint(messages) if feedback else None
        if isinstance(messages, str):
            messages = [{"role": "user", "content": messages}]
        response = await llm.chat(messages, tag="gepa_reflect")
        budget.record_tokens(response.usage.total_tokens)
        attempt.reflection_usage = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "input_chars": sum(len(m["content"]) for m in messages),
            **({"request_sha": request_sha} if feedback else {}),
        }
        # Charge the dispatched call, then reject partial text before GEPA parses it.
        error = completion_error(response.finish_reason, require_stop=True)
        if error or not response.content.strip():
            raise ValueError(f"GEPA 改稿未正常完成，停止搜索（{error or 'empty_output'}）")
        return response.content

    grader = feedback.grader if feedback else None
    search = await execution.execute(
        execution.Gepa(
            prompt=start.content,
            train=[
                (c.id, (c.question, reflection_reference(c.expected_answer, grader))) for c in train
            ],
            validation=[c.id for c in validation],
            evaluate=evaluate,
            reflect=reflect,
            plan=plan,
            budget=budget,
            seed=seed,
            goal=goal,
            full_batch=feedback is not None,
            parent_cached=parent_cached if feedback is not None else None,
        )
    )
    result, stop = search.result, search.stop
    if len(pool) != len(result.candidates):
        raise RuntimeError("GEPA validation and candidate counts differ")
    baseline = val_scores[start.id]
    # Legacy deferred studies froze the best locally eligible draft. Do not
    # apply that study policy to an ordinary GEPA run or its reported winner.
    cohort_best = None
    cohort_score = result.val_aggregate_scores[0]
    front = set().union(*result.per_val_instance_best_candidates.values())
    history = []
    train_positions = {
        ident: i for i, ident in enumerate(run.run_config["dataset_split"]["train_ids"], 1)
    }
    first = None
    for row in search.history:
        step = row.attempt
        entry = {
            "round": step.number,
            "parent_index": step.parent,
            "current_best_index": row.previous_best,
            "training_ids": step.training_ids,
            "training_positions": [train_positions[i] for i in step.training_ids],
            "decision": step.reason,
            "pool_index": step.accepted_index,
            "reflection_usage": step.reflection_usage,
            "cumulative_usage": round_usage[step.number],
            "contrasts": [
                {
                    "failure_position": train_positions[pair["failure_id"]],
                    "success_position": train_positions.get(pair["success_id"]),
                    "similarity": pair["similarity"],
                }
                for pair in step.contrasts
            ],
        }
        if feedback:
            index = parent_batches[step.number]
            entry.update(
                development_batch=index,
                cached_answers=batches[index]["cached_answers"],
                **feedback.evidence[index],
            )
        history.append(entry)
        if step.number not in proposals:
            continue
        version, candidate = proposals[step.number]
        entry["candidate_id"] = candidate.id
        idx = step.accepted_index
        if idx is None:
            candidate.status = CandidateStatus.ELIMINATED
            candidate.scores = {"_rejection_reason": step.reason}
            if first is None:
                first = _first_proposal(start, step, candidate, None, round_usage[step.number])
            continue
        if pool[idx][0].id != version.id or version.content != step.proposal:
            raise RuntimeError("GEPA stored version mismatch")
        if feedback:
            entry["validation_batch"] = validation_batches[version.id]
        scored = val_scores[version.id]
        candidate.composite_score = result.val_aggregate_scores[idx]
        candidate.is_pareto_optimal = idx in front
        candidate.passed_constraints, constraints = runner._evaluate_constraints(
            scored,
            eval_config,
            run.run_config,
        )
        passed, violations = RegressionChecker.check_regression(
            runner._raw_scores_by_case(baseline, {"accuracy"}),
            runner._raw_scores_by_case(scored, {"accuracy"}),
            **regression,
        )
        candidate.regression_passed = passed
        candidate.scores = {
            "accuracy": candidate.composite_score,
            "_raw": {"accuracy": candidate.composite_score},
            "_constraint_violations": constraints,
            "_regression_violations": violations,
            "_validation": {str(s.test_case_id): s.scores["accuracy"] for s in scored},
        }
        if not passed or not candidate.passed_constraints:
            candidate.status = CandidateStatus.FILTERED
        else:
            candidate.status = CandidateStatus.PASSED
            if candidate.composite_score > cohort_score + minimum_improvement:
                cohort_best, cohort_score = candidate, candidate.composite_score
        if first is None:
            first = _first_proposal(start, step, candidate, cohort_best, round_usage[step.number])
    upstream = pool[result.best_idx][1]
    upstream_score = result.val_aggregate_scores[result.best_idx]
    # Preserve the original site checks as delivery evidence only. No new
    # comparison or local reranking is sent back to the upstream search.
    risk_passed = None
    if upstream is not None:
        risk_passed = bool(
            upstream.passed_constraints
            and upstream.regression_passed
            and upstream_score > result.val_aggregate_scores[0] + minimum_improvement
        )
    run.stop_reason = f"budget_exhausted:{stop}"
    db.commit()
    return SearchOutcome(
        baseline,
        [c for _, c in proposals.values()],
        cohort_best if plan.defer_locked else upstream,
        {
            "batch_protocol": "full_epoch_v1" if feedback else BATCH_PROTOCOL,
            "first_proposal": first or _first_proposal(start, None, None, None, _usage(budget)),
            "baseline_usage": round_usage[0],
            "reflection": plan.reflection,
            "pairing_protocol": PAIRING_PROTOCOL if plan.reflection == "contrastive" else None,
            "non_greedy_parent_rounds": sum(
                row["parent_index"] != row["current_best_index"] for row in history
            ),
            "metric_calls": result.total_metric_calls,
            "upstream_best_index": result.best_idx,
            "upstream_best_candidate_id": upstream.id if upstream else None,
            "upstream_best_score": upstream_score,
            "upstream_validation_risk_passed": risk_passed,
            "attempts": history,
            "batches": batches,
        },
    )
