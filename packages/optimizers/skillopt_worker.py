"""One isolated SkillOpt 0.2.0 process per job.

Upstream configures model backends globally and writes a training directory.
Only the parent owns credentials, the database, model clients and held-out data.
This script is launched by absolute path with python -I in a private directory.
"""

from __future__ import annotations

import inspect
import json
import random
import shutil
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path

from skillopt import prompts
from skillopt.datasets.base import SplitDataLoader
from skillopt.engine import trainer
from skillopt.envs.base import EnvAdapter
from skillopt.evaluation.gate import GateResult, evaluate_gate
from skillopt.gradient.reflect import run_minibatch_reflect
from skillopt.model import azure_openai
from skillopt.optimizer.lr_autonomous import decide_autonomous_learning_rate
from skillopt.optimizer.rewrite import rewrite_skill_from_suggestions
from skillopt.optimizer.skill import apply_patch_with_report
from skillopt.optimizer.update_modes import REWRITE_MODE, get_payload_items

# Release wheel omits *.md. Exact upstream files + MIT license are bundled.
TEMPLATES = Path(__file__).with_name("skillopt_prompts")
WIRE = sys.stdout
PIPE_LOCK = threading.Lock()


REFLECTION = {
    "failure": """Compare the observed and expected outcomes using the supplied feedback.
Locate the decision that failed. Separate missing guidance from a lapse in following
an existing rule. Identify what was already correct, even in a failed trajectory.
Check whether the proposed fix would reverse any such outcome. Distinguish a
prerequisite from evidence that the action actually happened.""",
    "success": """Look for contrasting successes: which fact, if absent or different,
would change the decision? A successful outcome can rule out a broader rule even
when it suggests no new action. Preserve such a boundary in patch.reasoning and,
when clarification is warranted, in the proposed change. Do not infer a general
trigger from incidental facts shared by successful trajectories. Where a broad
rule risks breaking a success, propose a scoped clarification even if the
common case is already covered. Leave the list empty if no change is needed.""",
}

MERGE = {
    "failure": """Compare the causes and conditions of the fixes. Two failures with the
same symptom may need different corrections. Keep distinct causes and preserve
correct outcomes identified within partially failed trajectories.""",
    "success": """Keep exceptions that distinguish similar successful cases. Generalize
the wording only when the resulting condition still predicts those outcomes.
Do not convert a frequent observation into a sufficient condition.""",
    "final": """Give failure fixes priority within their supported scope. Test each fix
against the success group's exceptions and the current skill. If a success would
be broken, retain the fix under its distinguishing condition and explicitly
preserve the successful branch. If the inputs give no discriminator, explain
the unresolved conflict in reasoning and avoid inventing a combined rule.""",
}


def evidence_prompt(template, stage, mode):
    """Keep the native role, schema, edit budget and slow-update instructions."""
    before, marker, schema = template.partition("Respond ONLY")
    if not marker:
        raise ValueError("Unknown SkillOpt prompt format")
    if stage.startswith("analyst_"):
        guidance = (
            REFLECTION[stage.removeprefix("analyst_")]
            + """
In patch.reasoning summarize the evidence for the condition, outcome and exception
in reusable terms. Keep case identifiers and copied answers out of the skill.
If writing an appendix reminder, preserve the same scope and exceptions."""
        )
    else:
        guidance = (
            MERGE[stage.removeprefix("merge_")]
            + """
Apply priority, generality and prevalence only within the same supported scope.
Before deduplicating, compare triggers, exclusions, precedence and effects.
Only combine equivalent decisions or explicitly conditional branches. Check the
result against the input rules in both directions: what would now change, and
what must stay unchanged? Summarize that check in reasoning. Keep source_type
and support_count grounded in the input. Batch size and merge depth alone do
not establish support for a new condition."""
        )
    if mode == REWRITE_MODE:
        delivery = (
            "Put the condition and its exception in the instruction itself, not only in motivation."
        )
    else:
        delivery = "Put the condition and its exception in the resulting skill text. Keep edit targets exact."
    return f"{before}## Evidence and scope\n{guidance}\n{delivery}\n\n{marker}{schema}"


def merge_templates(workdir, mode):
    # SkillOpt 0.2.0 loads the three generic Merge templates without an env
    # argument. Use the existing wheel template directory override in this
    # worker's private temporary directory, never edit the bundled originals.
    directory = shutil.copytree(TEMPLATES, workdir / "prompts")
    suffix = "_rewrite" if mode == REWRITE_MODE else ""
    for stage in ("merge_failure", "merge_success", "merge_final"):
        path = directory / f"{stage}{suffix}.md"
        template = path.read_text(encoding="utf-8")
        path.write_text(evidence_prompt(template, stage, mode), encoding="utf-8")
    return directory


def send(**message):
    print(json.dumps(message, ensure_ascii=False), file=WIRE, flush=True)


def request(event, **fields):
    # The original protocol has one outstanding request and no correlation ID.
    with PIPE_LOCK:
        send(event=event, **fields)
        return json.loads(sys.stdin.readline())


class _AnalystPipe:
    """Multiplex only the concurrent minibatch calls made by the pinned trainer."""

    def __init__(self):
        self.sequence = 0
        self.pending = {}
        self.reading = False
        self.broken = False
        self.condition = threading.Condition(PIPE_LOCK)

    def __call__(self, event, **fields):
        if event != "chat" or fields.get("stage") != "analyst":
            # Upstream joins its analyst pool before merge, gate or rollout.
            return request(event, **fields)
        with self.condition:
            if self.broken:
                raise RuntimeError("Analyst pipe failed")
            self.sequence += 1
            ticket = self.sequence
            self.pending[ticket] = None
            send(event=event, _analyst_id=ticket, **fields)

        # One of the waiting threads reads the next line. Release the lock
        # during the blocking read so other analysts can submit or return.
        while True:
            with self.condition:
                self.condition.wait_for(
                    lambda: not self.reading or self.pending[ticket] is not None
                )
                if self.broken:
                    raise RuntimeError("Analyst pipe failed")
                if self.pending[ticket] is not None:
                    return self.pending.pop(ticket)["reply"]
                self.reading = True
            try:
                packet = json.loads(sys.stdin.readline())
                with self.condition:
                    ident = packet["_analyst_id"]
                    if (
                        type(ident) is not int
                        or ident not in self.pending
                        or self.pending[ident] is not None
                        or "reply" not in packet
                    ):
                        raise ValueError("Unexpected analyst reply")
                    self.pending[ident] = packet
            except Exception:
                # A corrupt frame invalidates the pipe, not just this reader.
                with self.condition:
                    self.broken = True
                raise
            finally:
                with self.condition:
                    self.reading = False
                    self.condition.notify_all()


def chat(system, user, stage="optimizer", **kwargs):
    return request("chat", system=system, user=user, stage=stage), {}


class LoopForgeEnv(EnvAdapter):
    loader = None

    def get_dataloader(self):
        return self.loader

    def build_env_from_batch(self, batch, **kwargs):
        # EnvAdapter's fallback regenerates a batch from its seed, losing payload IDs.
        if self.loader is not None and batch.phase == "train":
            return batch.payload
        return super().build_env_from_batch(batch, **kwargs)

    prompt_profile = "official"
    verify_suggestions = False
    analyst_workers = 1
    failure_only = False
    minibatch_size = 8
    replay_seeds = None
    development = None
    # This is the official per-minibatch proposal limit, not the number of
    # updates applied to the merged pool. EnvAdapter.reflect requires both.
    edit_budget = inspect.signature(run_minibatch_reflect).parameters["edit_budget"].default

    def get_task_types(self):
        return ["instruction"]

    def _reflection_prompt(self, template, stage):
        if self.prompt_profile == "official":
            return template
        mode = getattr(self, "_cfg", {}).get("skill_update_mode", "patch")
        return evidence_prompt(template, stage, mode)

    def get_error_minibatch_prompt(self):
        return self._reflection_prompt(super().get_error_minibatch_prompt(), "analyst_failure")

    def get_success_minibatch_prompt(self):
        return self._reflection_prompt(super().get_success_minibatch_prompt(), "analyst_success")

    def reflect(self, results, skill_content, out_dir, **kwargs):
        # Extending an epoch reshuffles even the historical batches. Restore
        # their original order only while verifying archived requests.
        if self.replay_seeds is not None:
            kwargs["random_seed"] = next(self.replay_seeds, kwargs.get("random_seed"))
        patches = super().reflect(results, skill_content, out_dir, **kwargs)
        if self.verify_suggestions:
            self._probe(patches, skill_content, kwargs.get("step_buffer_context", ""))
        return patches

    def _probe(self, patches, parent, history):
        # Trial drafts never become trainer candidates or alter the raw proposals.
        mode = self._cfg.get("skill_update_mode", "patch")
        proposals = {}
        for raw in patches:
            if not isinstance(raw, dict) or not isinstance(raw.get("patch"), dict):
                continue
            for item in get_payload_items(raw["patch"], mode):
                if isinstance(item, dict):
                    identity = json.dumps(item, sort_keys=True)
                    _, sources = proposals.setdefault(identity, (item, set()))
                    sources.add(raw.get("source_type", "failure"))
        if not proposals:
            return
        request("probe_start", parent=parent, count=len(proposals))
        for item, sources in proposals.values():
            content = self._draft(parent, item, mode, history)
            request("probe_item", item=item, sources=sorted(sources), content=content)
        request("probe_done")

    def _draft(self, parent, item, mode, history):
        if not isinstance(item, dict):
            return None
        if mode == REWRITE_MODE:
            draft = rewrite_skill_from_suggestions(
                parent,
                {"revise_suggestions": [item]},
                step_buffer_context=history,
                env=self._cfg.get("env"),
            )
            return draft["new_skill"] if draft else None
        content, _ = apply_patch_with_report(parent, {"edits": [item]})
        return content

    def build_train_env(self, batch_size, seed, **kwargs):
        if self.development:
            # The stock trainer calls this adapter for both ordinary batches
            # and paired epoch rollouts. IDs are local to the development split.
            if batch_size == len(self.development):
                return self.development
            return random.Random(seed).sample(self.development, batch_size)
        return ["train"] * batch_size

    def build_eval_env(self, env_num, split, seed, **kwargs):
        if split != "valid_seen":
            raise ValueError("Only selection is available to SkillOpt")
        return ["validation"] * env_num

    def rollout(self, env_manager, skill_content, out_dir, **kwargs):
        partition = "train" if isinstance(env_manager[0], dict) else env_manager[0]
        extra = {}
        if self.development and Path(out_dir).name in {"rollout_prev", "rollout_curr"}:
            partition = Path(out_dir).name
            extra["positions"] = [int(item["id"]) for item in env_manager]
        elif self.loader is not None and partition == "train":
            extra["positions"] = [item["id"] for item in env_manager]
        rows = request("rollout", partition=partition, content=skill_content, **extra)
        if len(rows) != len(env_manager):
            raise ValueError("Incomplete rollout")
        if partition != "validation":
            for row in rows:
                dest = Path(out_dir) / "predictions" / str(int(row["id"]))
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "conversation.json").write_text(
                    json.dumps(row.pop("conversation"), ensure_ascii=False), encoding="utf-8"
                )
        return rows


def observe_slow_updates():
    """Pass native documents across the pipe, including validation-cache hits."""
    optimize = trainer.run_slow_update

    def observe_result(*args, **kwargs):
        pairs = kwargs["comparison_pairs"]
        request("slow_pairs", pairs=[(int(p["id"]), p["category"]) for p in pairs])
        result = optimize(*args, **kwargs)
        if not result or not result.get("slow_update_content"):
            request("slow_empty")
        return result

    trainer.run_slow_update = observe_result
    for name, kind in (
        ("inject_empty_slow_update_field", "placeholder"),
        ("replace_slow_update_field", "proposal"),
    ):
        original = getattr(trainer, name)

        def traced(parent, *args, fn=original, event=kind):
            result = fn(parent, *args)
            request("slow_document", kind=event, parent=parent, content=result)
            return result

        setattr(trainer, name, traced)


def observe_appendix():
    """Forward the official working copy without changing how notes are selected."""
    # Consolidation uses the trainer's direct import, not azure_openai.chat_optimizer.
    trainer.chat_optimizer = chat
    inject = trainer.inject_empty_appendix_field
    flush = trainer._flush_skill_aware_appendix

    def placeholder(parent):
        content = inject(parent)
        request("appendix", kind="initial", parent=parent, content=content)
        return content

    def update(parent, patches, record, directory, cfg):
        content = flush(parent, patches, record, directory, cfg)
        request("appendix", kind="flush", parent=parent, content=content)
        return content

    trainer.inject_empty_appendix_field = placeholder
    trainer._flush_skill_aware_appendix = update


def trace_decision(pool, probe_env=None, **kwargs):
    # 0.2.0 selects references into the merged list. Preserve identity even
    # when several proposals have equal text or the model repeats an index.
    pool[:] = get_payload_items(kwargs["merged_patch"], kwargs["update_mode"])
    if probe_env is not None and pool:
        parent = kwargs["skill_content"]
        pending = request("pool_start", parent=parent, pool=pool)
        for index in pending:
            content = probe_env._draft(
                parent, pool[index], kwargs["update_mode"], kwargs.get("step_buffer_context", "")
            )
            request("pool_item", index=index, content=content)
        request("pool_done")
    decision = decide_autonomous_learning_rate(**kwargs)
    request(
        "lr_decision",
        decision={k: v for k, v in decision.items() if k not in {"raw_response", "error"}},
        pool=pool,
    )
    return decision


def observe_rewrite(pool):
    """Observe both sides of the native call, including empty selections and skips."""
    rewrite = trainer.rewrite_skill_from_suggestions

    def traced(skill, patch, **kwargs):
        items = get_payload_items(patch, REWRITE_MODE)
        indices = {id(item): i for i, item in enumerate(pool)}
        request(
            "rewrite_selection",
            suggestions=items,
            selected_indices=[indices[id(item)] for item in items],
            ranking_details=patch.get("ranking_details"),
            reasoning=patch.get("reasoning", ""),
        )
        result = rewrite(skill, patch, **kwargs)
        request(
            "rewrite_result",
            parent=skill,
            content=result["new_skill"] if result else None,
            change_summary=result.get("change_summary", []) if result else [],
            reasoning=result.get("reasoning") if result else None,
        )
        return result

    trainer.rewrite_skill_from_suggestions = traced


def trace_patch(pool, skill, patch):
    content, reports = apply_patch_with_report(skill, patch)
    indices = {id(edit): i for i, edit in enumerate(pool)}
    request(
        "edits",
        edits=patch["edits"],
        selected_indices=[indices.get(id(edit)) for edit in patch["edits"]],
        ranking_details=patch.get("ranking_details"),
        content=content,
        statuses=[report["status"] for report in reports],
        reasoning=patch.get("reasoning", ""),
    )
    return content, reports


def replay_patch(skill, patch):
    """Recover v1 patch behavior only for archived offline runs."""

    def finish(content, reports):
        request(
            "edits",
            edits=patch["edits"],
            content=content,
            statuses=[report["status"] for report in reports],
        )
        return content, reports

    updated = skill
    reports = []
    for edit in patch["edits"]:
        target = edit.get("target")
        if edit.get("op") != "append" and (
            not isinstance(target, str)
            or not target.strip()
            or target not in updated
            or updated.find(target) != updated.rfind(target)
        ):
            return finish(skill, [{"status": "skipped_ambiguous_target"}])
        updated, report = apply_patch_with_report(updated, {"edits": [edit]})
        if not report[0]["status"].startswith("applied") or not updated.strip():
            return finish(skill, report)
        reports.extend(report)
    return finish(updated, reports)


def traced_gate(*, official_gate, **kwargs):
    """Return the upstream decision verbatim. Only older comparisons used a veto."""
    upstream = evaluate_gate(**kwargs)
    allow = request(
        "gate",
        step=kwargs["global_step"],
        parent=kwargs["current_skill"],
        content=kwargs["candidate_skill"],
        action=upstream.action,
        score=kwargs["cand_hard"],
    )
    if official_gate or allow or upstream.action == "reject":
        return upstream
    return GateResult(
        action="reject",
        current_skill=kwargs["current_skill"],
        current_score=kwargs["current_score"],
        best_skill=kwargs["best_skill"],
        best_score=kwargs["best_score"],
        best_step=kwargs["best_step"],
    )


def split_loader(job):
    # Only local integer positions. No questions, labels or held-out records on disk.
    root = Path("splits")
    for name, count in (
        ("train", job["train_count"]),
        ("val", job["validation_count"]),
        ("test", 0),
    ):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "ids.json").write_text(json.dumps([{"id": i} for i in range(count)]))
    loader = SplitDataLoader(split_dir=str(root), split_mode="split_dir")
    loader.setup({})
    return loader


def observe_history(job):
    # Preserve the official rejection history, without sending validation
    # scores back to the optimizer. Only the selection action is disclosed.
    format_buffer = trainer._format_step_buffer

    def trace_buffer(rows):
        if job["audit_evidence"] and rows:
            # Report only history actually rendered for another step. The last
            # step of a completed epoch has no subsequent consumer.
            last = rows[-1]
            request("history", step=last["step"], patterns=last["failure_patterns"])
        history = format_buffer(
            [{**row, "score_before": "withheld", "score_after": "withheld"} for row in rows]
        )
        if history and job.get("decision_evidence"):
            return (
                "Historical rollouts only. Counts refer to each earlier step's input "
                "before its update. They are not current failure counts.\n" + history
            )
        return history

    trainer._format_step_buffer = trace_buffer


def main():
    global TEMPLATES
    job = json.loads(sys.stdin.readline())
    if job.get("profile") == "official_defaults":
        # This process has only the verified source checkout on its import path.
        sys.path.insert(1, str(Path(__file__).resolve().parent))
        from skillopt_defaults import RecipeError, run

        observe_history(job)
        trainer.evaluate_gate = lambda **kw: traced_gate(official_gate=True, **kw)
        try:
            pipe = _AnalystPipe() if job.get("parallel_analysts") is True else request
            result = run(job, split_loader(job), pipe, trace_patch)
        except RecipeError as exc:
            send(event="recipe_error", field=str(exc))
            return
        send(event="done", **result)
        return
    if "skill_aware_gate_appendix" in job:
        TEMPLATES = Path(prompts.__file__).resolve().parent
        if not TEMPLATES.is_relative_to(Path.cwd()):
            raise RuntimeError("Expected private SkillOpt source build")
    seed_path = Path("initial.md")
    seed_path.write_text(job["content"], encoding="utf-8")
    mode = job.get("skill_update_mode", "patch")
    profile = job.get("skillopt_prompt_profile", "official")
    templates = merge_templates(Path.cwd(), mode) if profile == "evidence_v1" else TEMPLATES
    prompts._PROMPTS_DIR = str(templates)
    prompts.load_prompt("lr_autonomous")
    if mode == REWRITE_MODE:
        prompts.load_prompt("rewrite_skill")
    for template in (
        "analyst_error",
        "analyst_success",
        "merge_failure",
        "merge_success",
        "merge_final",
        "ranking",
    ):
        prompts.load_prompt(template + "_rewrite" if mode == REWRITE_MODE else template)
    # Scope these extension points to this child. The official trainer still
    # owns reflection, aggregation, ranking, history, caching and selection.
    azure_openai.chat_optimizer = chat
    trainer.evaluate_gate = lambda **kwargs: traced_gate(
        official_gate=job["official_gate"], **kwargs
    )
    env = LoopForgeEnv()
    env.prompt_profile = profile
    env.verify_suggestions = job.get("verify_suggestions", False)
    # EnvAdapter.reflect passes this instance attribute to run_minibatch_reflect.
    # Do not filter the rollout or change the separate SAR appendix policy.
    env.failure_only = job.get("failure_only", False)
    if "minibatch_size" in job:
        env.minibatch_size = job["minibatch_size"]
    env.replay_seeds = iter(job.get("replay_reflection_seeds", ()))
    if job["historical_replay"]:
        # Compatibility for exact-request replay of archived paired_patch_v1 runs.
        env.edit_budget = 2
        trainer.apply_patch_with_report = replay_patch
    else:
        pool = []
        probe_env = env if job.get("decision_evidence") else None
        trainer.decide_autonomous_learning_rate = lambda **kw: trace_decision(pool, probe_env, **kw)
        if mode == REWRITE_MODE:
            observe_rewrite(pool)
        else:
            trainer.apply_patch_with_report = lambda skill, patch: trace_patch(pool, skill, patch)
    observe_history(job)
    cfg = {
        "out_root": "run",
        "skill_init": str(seed_path),
        "optimizer_model": "loopforge-optimizer",
        "target_model": "loopforge-target",
        "seed": job["seed"],
        "num_epochs": 1,
        "accumulation": 1,
        # Each step replays the same development set. A single epoch keeps
        # the upstream rejected-edit buffer alive across all requested steps.
        "train_size": job["rounds"] * job["train_count"],
        "batch_size": job["train_count"],
        "sel_env_num": job["validation_count"],
        "analyst_workers": LoopForgeEnv.analyst_workers,
        "failure_only": env.failure_only,
        "edit_budget": env.edit_budget,
        "lr_control_mode": "fixed" if job["historical_replay"] else "autonomous",
        "merge_batch_size": 4,
        "skill_update_mode": mode,
        "use_gate": True,
        "gate_metric": "hard",
        "use_slow_update": False,
        "use_meta_skill": False,
        "eval_test": False,
    }
    if job.get("epochs"):
        cfg["num_epochs"] = job["epochs"]
        cfg["train_size"] //= job["epochs"]
        if job["slow_samples"]:
            prompts.load_prompt("slow_update")
            env.development = job["development"]
            observe_slow_updates()
            cfg.update(
                use_slow_update=True,
                slow_update_gate_with_selection=True,
                slow_update_samples=job["slow_samples"],
                longitudinal_pair_policy="mixed",
            )
    if job.get("skill_aware"):
        observe_appendix()
        if "skill_aware_gate_appendix" in job:
            cfg["skill_aware_gate_appendix"] = job["skill_aware_gate_appendix"]
        cfg.update(
            use_skill_aware_reflection=True,
            skill_aware_consolidate_threshold=job["consolidate_threshold"],
        )
    if "train_batch_size" in job:
        env.loader = split_loader(job)
        cfg.update(train_size=job["train_count"], batch_size=job["train_batch_size"])
    summary = trainer.ReflACTTrainer(cfg, env).train()
    extra = {}
    if job.get("epochs") or job.get("skill_aware"):
        best_file = Path("run/best_skill.md")
        extra = {
            "best_content": best_file.read_text() if best_file.exists() else seed_path.read_text(),
            "current_content": trainer._load_skill("run", summary["total_steps"]),
            "best_origin": summary["best_origin"],
            "current_origin": summary["current_origin"],
        }
    send(
        event="done",
        steps=summary["total_steps"],
        best=summary["best_step"],
        accepted=summary["total_accepts"],
        rejected=summary["total_rejects"],
        skipped=summary["total_skips"],
        **extra,
    )


if __name__ == "__main__":
    # The training log includes task material and must not enter server logs.
    with redirect_stdout(sys.stderr):
        main()
