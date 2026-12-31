"""Frozen, data-only offline jobs shared by the preview API and the separate worker."""

import os
import subprocess
from dataclasses import asdict
from typing import Literal

import yaml
from pydantic import Field

from packages.evaluation import archives as ar
from packages.evaluation.comparison import TrialKey, fingerprint
from packages.evaluation.dimensions import evaluate
from packages.evaluation.skill_bundle import Bundle, Response, Strict, parse
from scripts import pi_eval, pi_sandbox, skill_dimensions, skill_eval, skill_reliability
from scripts.delivery_policy import DeliveryPolicy
from scripts.skill_sandbox import Fixture

REQUIRED = {"SKILL.md", "dataset.jsonl", "config.yaml"}
AGENT_FILES = REQUIRED | {"fixture.jsonl", "probes.jsonl"}
ZERO = {"requests": 0, "micro_cny": 0}
FRAMEWORK = {"skillevaluator": "1.5.0", "harbor": "0.27.0", "opencode": "1.19.5"}


class Submission(Strict):
    project_id: int = Field(gt=0)
    name: str = Field(min_length=1, max_length=100)
    mode: Literal["simulation", "imported", "agent_execution"]
    files: dict[str, str]
    agent: Literal["opencode", "pi"] = "opencode"


class Confirmation(Strict):
    plan_id: str
    seal: str
    evidence_jsonl: str


def prepare(spec, root):
    """Files are UTF-8 strings under fixed names; never accept an evaluator or a path."""
    names = set(spec.files)
    scripted = spec.mode == "agent_execution"
    valid = names == AGENT_FILES if scripted else REQUIRED <= names <= REQUIRED | {"checks.yaml"}
    if not valid or not spec.name.strip():
        raise ValueError("invalid pack")
    for name, raw in spec.files.items():
        if not raw.strip():
            raise ValueError("empty pack member")
        if name.endswith(".yaml") and any(
            isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(raw)
        ):
            raise ValueError("no YAML aliases")
        (root / name).write_bytes(raw.encode())
    bundle = Bundle(root, trust_evaluator=False)
    cfg = bundle.config
    if len(cfg.business) > 120 or any(len(k) > 180 for k in bundle.items):
        raise ValueError("case identifier too long")
    if spec.agent == "pi" and spec.mode != "simulation":
        raise ValueError("unsupported agent mode")
    if spec.mode in ("simulation", "agent_execution"):
        if cfg.model != "deepseek-flash" or cfg.grader != "strict_json":
            raise ValueError("unsupported sandbox contract")
        if any(len(t.input_json.encode()) > 16384 for t in bundle.tasks.values()):
            raise ValueError("input exceeds the sandbox file limit")
    if scripted:
        from scripts.agent_execution import prepare as prepare_agent

        _, plan, _, _ = prepare_agent(root, bundle=bundle)
        return bundle, plan
    plan = pi_eval.plan_for(bundle) if spec.agent == "pi" else bundle.plan(spec.mode)
    checks = spec.files.get("checks.yaml")
    if checks is not None:
        if spec.mode != "simulation":
            raise ValueError("file checks require a sandbox")
        DeliveryPolicy.bind("checked", bundle.tasks, checks)
    return bundle, plan


def describe(spec, bundle, plan):
    cfg = bundle.config
    # A cost cap does not bound CPU or the number of slots created by repeats.
    count = len(plan.cases) * len(plan.ids) * plan.repeats
    if count > 4096:
        raise ValueError("offline plan exceeds 4096 trials")
    simulated = spec.mode in ("simulation", "agent_execution")
    framework = FRAMEWORK
    if spec.agent == "pi":
        framework = {k: v for k, v in FRAMEWORK.items() if k != "opencode"}
        framework["pi"] = pi_sandbox.VERSION
    context = {
        "project_id": spec.project_id,
        "name": spec.name,
        "mode": spec.mode,
        "business": cfg.business,
        "grader": cfg.grader,
        "model": None,
        "configured_model": cfg.model,
        "framework": framework if simulated else None,
        "planned": count,
        "cases": len(plan.cases),
        "repeats": plan.repeats,
        "variants": {k: plan.context["execution_modes"][k] for k in plan.ids},
        "limits": ZERO,
        "permissions": {
            "network": "loopback" if simulated else "none",
            "read": ["input/{case}/request.json", "result.json"] if simulated else [],
            "write": ["result.json"] if simulated else [],
            "skill": "D" if simulated else None,
        },
        "manifest": {k: ar.digest(v.encode()) for k, v in spec.files.items()},
        "plan_sha": fingerprint(asdict(plan)),
        "runtime_sha": fingerprint(
            {
                path: ar.digest((ar.ROOT / path).read_bytes())
                for path in (
                    "packages/evaluation/skill_bundle.py",
                    "packages/evaluation/graders.py",
                    "packages/evaluation/comparison.py",
                    "packages/evaluation/dimensions.py",
                    "packages/evaluation/agent_delivery.py",
                    "packages/evaluation/reliability.py",
                    "packages/evaluation/jobs.py",
                    "packages/evaluation/archives.py",
                    "scripts/skill_eval.py",
                    "scripts/skill_dimensions.py",
                    "scripts/skill_reliability.py",
                    "scripts/skill_runtime.py",
                    "scripts/skill_sandbox.py",
                    *(
                        (
                            "scripts/agent_execution.py",
                            "scripts/agent_execution_report.py",
                            "packages/evaluation/agent_archive.py",
                            "packages/evaluation/agent_outcomes.py",
                            "packages/evaluation/harness.py",
                            "examples/benchmark/skill-execution/workspace_snapshot.py",
                        )
                        if spec.mode == "agent_execution"
                        else ()
                    ),
                    "scripts/probe_nvidia_local.py",
                    *(
                        ("scripts/pi_sandbox.py", "scripts/pi_eval.py")
                        if spec.agent == "pi"
                        else ()
                    ),
                    "scripts/skill_gateway.py",
                    "scripts/delivery_policy.py",
                    "examples/benchmark/skill-execution/grader.py",
                    "examples/benchmark/skill-execution/snapshot.py",
                )
            }
        ),
    }
    if spec.agent == "pi":
        context["permissions"]["read"].append("SKILL.md (Skill arm only)")
    return context


def template(spec, bundle, plan):
    if spec.mode == "agent_execution":
        return []
    if spec.mode == "simulation":
        return [{"case": uid, "load_skill": None, "answer": None} for uid in bundle.items]
    return list(skill_eval.template(plan))


def validate_evidence(mode, bundle, plan, text):
    if mode == "agent_execution":
        ar.require(text == "", "unexpected_evidence")
        return
    expected = {k.case if mode == "simulation" else k: c for k, c in plan.expected()}
    for line in text.splitlines():
        raw = parse(line)
        if mode == "simulation":
            fixture = Fixture.model_validate(raw)
            if not fixture.answer.strip() or len(fixture.answer.encode()) > 4096:
                raise ValueError("invalid scripted file")
            expected.pop(fixture.case)
        else:
            r = Response.model_validate(raw)
            k = TrialKey(bundle.config.business, "execution", r.case, r.repeat, r.candidate)
            if expected.pop(k) != r.contract:
                raise ValueError("response contract mismatch")
    if expected:
        raise ValueError("incomplete evidence")


def simulate(pack, out, fixture, *, agent="opencode"):
    """Invoke the installed scripted Harbor transport in its own environment, without API keys."""
    nv = ar.ROOT / "benchmark_runs/nvcheck"
    python = nv / "nv/bin/python"
    if agent == "pi":
        pi_sandbox.package_dir()
    elif agent != "opencode" or not (nv / "bin/opencode").is_file():
        raise RuntimeError("sandbox_unavailable")
    if not python.is_file():
        raise RuntimeError("sandbox_unavailable")
    env = {
        "LANG": "en_US.UTF-8",
        "HOME": str(pack.parent),
        "PYTHONNOUSERSITE": "1",
        "PATH": str(nv / "bin") + os.pathsep + os.environ.get("PATH", os.defpath),
    }
    if fixture is None and agent == "opencode":
        args = ["scripts.agent_execution", str(pack), "--capture", "--out", str(out)]
    else:
        module = "scripts.pi_eval" if agent == "pi" else "scripts.skill_eval"
        args = [module, str(pack), str(out), "--simulate", str(fixture)]
    subprocess.run(
        [str(python), "-B", "-m", *args],
        cwd=ar.ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=1800,
    )


def execute(run_id, root, bundle, context, evidence, notify):
    name = context["business"]
    simulated = context["mode"] == "simulation"
    pack = root / "pack"
    if context["mode"] == "agent_execution":
        from .agent_archive import execute as execute_agent

        return execute_agent(run_id, pack, root / "sandbox", bundle, context, notify)
    traces = {}
    hints = {}
    checks = {}
    if simulated:
        fixture = pack / "fixture.jsonl"
        fixture.write_bytes(evidence.encode())
        out = root / "sandbox"
        notify("sandbox")
        agent = "pi" if "pi" in context["framework"] else "opencode"
        if agent == "pi":
            simulate(pack, out, fixture, agent=agent)
        else:
            simulate(pack, out, fixture)
        if skill_dimensions.file_issues(bundle, out):
            raise ValueError("incomplete simulation")
        replay = pi_eval.replay if agent == "pi" else skill_dimensions.simulation
        plan, grades, observations, _ = replay(bundle, out, fixture)
        traces = ar.records(
            {out / f: (out / f).read_bytes() for f in ("agent.json", "replies.json")}, out
        )
    else:
        path = root / "responses.jsonl"
        path.write_bytes(evidence.encode())
        plan, grades, observations, _ = skill_dimensions.submitted(bundle, path)
    notify("scoring")
    summary, items = evaluate(plan, grades, observations)
    if not summary["complete"] or summary["valid"] != context["planned"]:
        raise ValueError("incomplete comparison")
    if simulated and "checks.yaml" in context["manifest"]:
        policy = DeliveryPolicy.bind("checked", bundle.tasks, (pack / "checks.yaml").read_text())
        hints = {
            r["subject_sha"]: r
            for r in skill_reliability.audit(policy, items, skill_eval.load(out / "replies.json"))
        }
        checks[name] = {
            "kind": "offline_final_file_check",
            "observed_effect": None,
            "total": skill_reliability.summarize(list(hints.values())),
        }
    groups = summary["arms"]
    for group in groups.values():
        group["cost"] = group.pop("historical_cost")
    report = ar.Report(
        run_id=str(run_id),
        source=context["mode"],
        stages=("P0", "P1"),
        businesses=(name,),
        variants=plan.ids,
        repeats=plan.repeats,
        planned=summary["planned"],
        seal=fingerprint([context, ar.digest(evidence.encode())]),
        complete=True,
        valid=summary["valid"],
        cases=len(bundle.items),
        model=None,
        limits=context["limits"],
        plan_sha={"preview": context["plan_sha"], "execution": summary["plan_sha"]},
        skill_sha={name: bundle.manifest["SKILL.md"]},
        totals=None,
        offline=summary["offline"],
        overall=groups,
        by_business={name: groups},
        by_skill={},
        by_scope={},
        assessments=summary["assessments"],
        arm_labels=ar.ARMS,
        offline_file_checks=checks,
        framework=context["framework"],
        permissions=context["permissions"],
        price_micro=None,
    )
    cases = {c.case: c for c in plan.cases}
    trials = {}
    for row in items:
        key = TrialKey(**row["grade"]["key"])
        item = bundle.items[key.case]
        case = {**asdict(cases[key.case]), "prompt": item.prompt, "input": item.input}
        trial = ar.detail(report, case, key, row, key.candidate, traces)
        if not simulated:
            trial.ledger = "imported"
        if trial.execution and checks:
            hint = hints.pop(row["subject_sha"])
            trial.offline_file_check = {"check": hint["check"], "outcome": hint["outcome"]}
        trials[key] = trial
    if traces or hints or len(trials) != report.planned:
        raise ValueError("unmatched evidence")
    return report, trials
