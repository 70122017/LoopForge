"""Run the paper's GEPA control loop with synthetic DSPy programs in a private worker."""

import ast
import copy
import hashlib
import inspect
import io
import json
import os
import runpy
import shlex
import sys
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

# Fixture shapes only. Never infer a paper score or a dataset hash from these.
SHAPES = {
    "hoverBench": (150, 300, 4),
    "HotpotQABench": (150, 300, 4),
    "Papillon": (111, 111, 2),
    "IFBench": (150, 300, 2),
    "LiveBenchMathBench": (121, 121, 1),
    "AIMEBench": (45, 45, 1),
}


def module(name, **attrs):
    mod = sys.modules[name] = ModuleType(name)
    vars(mod).update(attrs)
    if "." in name:
        parent, child = name.rsplit(".", 1)
        setattr(sys.modules[parent], child, mod)
    return mod


class Signature:
    def __init__(self, instructions="0"):
        self.instructions = instructions

    def with_instructions(self, text):
        return Signature(text)


class Program:
    def __init__(self, n):
        self.predictors = [
            (f"module_{i}", SimpleNamespace(signature=Signature())) for i in range(n)
        ]
        self.lm = "fixture"

    def get_lm(self):
        return self.lm

    def set_lm(self, lm):
        self.lm = lm

    def named_predictors(self):
        return self.predictors

    def deepcopy(self):
        return copy.deepcopy(self)

    def save(self, *args, **kw):
        pass


class Logger:
    def __init__(self, *args):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def log(self, *args, **kw):
        if "Exception during" in str(args) or "Traceback" in str(args):
            raise RuntimeError(str(args))


class Evaluate:
    def __init__(self, **kwargs):
        vars(self).update(kwargs)

    def __call__(self, program):
        changed = {int(p.signature.instructions) for _, p in program.named_predictors()} - {0}
        # Complementary improvements and occasional ties exercise both branches.
        if self.devset[0] >= 10000:
            scores = [int(i - 10000 in changed) for i in self.devset]
        else:
            scores = [int(max(changed, default=0) % 3 != 0)] * len(self.devset)
        return sum(scores) / len(scores), [{} for _ in scores], scores


def install_fixtures():
    module(
        "dspy",
        Module=Program,
        LM=object,
        Prediction=object,
        Example=object,
        Evaluate=Evaluate,
        dsp=SimpleNamespace(utils=SimpleNamespace(settings=SimpleNamespace(lm="fixture"))),
    )
    module("dspy.teleprompt", Teleprompter=object, MIPROv2=object)
    module("dspy.teleprompt.teleprompt", Teleprompter=object)
    module("dspy.teleprompt.grpo", GRPO=object)
    module(
        "dspy.teleprompt.bootstrap_finetune",
        bootstrap_trace_data=None,
        FailedPrediction=type("FailedPrediction", (), {}),
    )

    def noop(*args, **kwargs):
        pass

    module("wandb", login=noop, init=noop, log=noop)
    dspy = sys.modules["dspy"]
    dspy.settings = SimpleNamespace(adapter=None)
    dspy.configure = noop
    dspy.LM = lambda **kw: SimpleNamespace(history=[], options=kw)
    module("dspy.clients")
    module("dspy.clients.lm_local_arbor", ArborProvider=lambda: "ArborProvider")
    import gepa_artifact.benchmarks
    import gepa_artifact.utils

    module("gepa_artifact.utils.capture_stream_logger", Logger=Logger)
    module("gepa_artifact.utils.json_default_encoder", json_encoder=str)
    module(
        "gepa_artifact.utils.metric_logger",
        MetricWithLogger=lambda **kw: nullcontext(),
        CounterWithLock=object,
    )
    module(
        "gepa_artifact.benchmarks.benchmark",
        EvaluationResult=lambda **kw: SimpleNamespace(optimizer_program_scores=[], **kw),
    )
    import gepa_artifact.gepa  # noqa: F401 - parent namespace for the fixture

    module("gepa_artifact.gepa.instruction_proposal", ProposeNewInstructionModule=None)


def literal(file, name):
    for node in ast.walk(ast.parse(Path(file).read_text())):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise ValueError(name)


def configuration():
    install_fixtures()
    module("scripts", __path__=[str(Path("scripts").resolve())])
    from scripts import experiment_configs as ec
    from scripts import run_experiments as runner

    runner.wandb_api_key = "offline"
    optimizers = {}
    for name, cfg in ec.get_optimizers():
        if name not in ("GEPA", "GEPA-MERGE"):
            continue
        defaults = {
            k: p.default
            for k, p in inspect.signature(cfg.optimizer).parameters.items()
            if p.default is not inspect.Parameter.empty and k != "wandb_api_key"
        }
        optimizers[name] = {
            "init": {**defaults, **cfg.init_args, "use_wandb": True},
            "compile": cfg.compile_args,
            "launcher": cfg.langProBe_configs,
        }
    programs = {b: p for b, p, _ in literal(ec.__file__, "known_max_calls")}

    def metadata():
        entries = []
        for bench, (train, val, n) in SHAPES.items():
            program = Program(n)
            program._name = programs[bench]
            dataset = SimpleNamespace(
                train_set=list(range(train)),
                val_set=list(range(10000, 10000 + val)),
                test_set=[20000],
            )
            entries.append(
                SimpleNamespace(
                    name=bench,
                    program=[program],
                    benchmark=lambda data=dataset: data,
                    num_threads=32,
                    metric=None,
                    metric_with_feedback=lambda *_: SimpleNamespace(score=0, feedback="fixture"),
                    feedback_fn_maps=None,
                )
            )
        return entries

    runner.get_benchmarks = metadata
    models = {}
    runs = {}
    commands = io.StringIO()
    with redirect_stdout(commands):
        runpy.run_module("scripts.generate_launch_commands")
    for line in commands.getvalue().splitlines():
        argv = shlex.split(line)
        if argv[argv.index("--optim_name") + 1] not in optimizers:
            continue
        with patch.object(sys, "argv", argv[4:]), patch.dict(os.environ, OPENAI_API_KEY="offline"):
            args = vars(runner.parse_arguments())
        lm = args.pop("lm_config")
        lm.pop("api_key")
        models[lm["name"]] = runner.create_lm(lm).options
        variant = args["optim_name"]
        bench = args["benchmark_name"]
        key = f"{bench}/{lm['name']}/{variant}"
        if key in runs:
            raise ValueError("duplicate launch")
        budget = ec.get_max_invocations(
            bench, args["prog_name"], lm["name"], args["use_cache_from_opt"]
        )
        runs[key] = {"arguments": args, "max_metric_calls": budget}
    return {"optimizers": optimizers, "models": models, "runs": runs, "fixture_shapes": SHAPES}


def simulate(config, root):
    from scripts import experiment_configs as ec
    from scripts import run_experiments as runner

    runner.BASE_EXPERIMENT_DIR = str(root)
    return {run: simulate_one(config, run, root, ec, runner) for run in config["runs"]}


def simulate_one(config, run, root, ec, runner):
    from gepa_artifact.gepa import gepa as core
    from gepa_artifact.gepa import gepa_utils

    bench, model, variant = run.split("/")
    spec = config["runs"][run]
    train, val, n = config["fixture_shapes"][bench]
    cfg = config["optimizers"][variant]
    args = spec["arguments"]
    params = {**cfg["init"], "seed": args["seed"], "max_metric_calls": spec["max_metric_calls"]}
    # Empty cache markers satisfy the launcher's dependency on the previous MIPRO run.
    cache_name = "_".join([bench, args["prog_name"], args["use_cache_from_opt"], model])
    for base, leaf in [
        ("experiment_cache_dirs", ".dspy_cache"),
        ("experiment_runs", "evaluation_results"),
    ]:
        (root / base / f"seed_{args['seed']}" / cache_name / leaf).mkdir(
            parents=True, exist_ok=True
        )
    lm = next(dict(m) for m in ec.LM_CONFIGS if m["name"] == model)
    lm.pop("api_key")
    if runner.create_lm(lm).options != config["models"][model]:
        raise ValueError("LM options mismatch")
    observed = []
    original = core.GEPA.compile

    def inspect_compile(engine, student, **kwargs):
        if any(getattr(engine, key) != value for key, value in params.items()):
            raise ValueError("GEPA arguments changed")
        if len(student.named_predictors()) != n or len(kwargs["valset"]) != val:
            raise ValueError("fixture shape changed")
        best = original(engine, student, **kwargs)
        observed.append((engine, best))
        return best

    batches = []

    def bootstrap(program, dataset, **kw):
        batch = dataset
        if len(batch) != params["num_dspy_examples_per_gepa_step"] or not set(batch) <= set(
            range(train)
        ):
            raise ValueError("invalid reflection batch")
        batches.append(batch)
        return [
            {
                "example": i,
                "prediction": {},
                "score": 0,
                "trace": [(pred, {"id": i}, {}) for _, pred in program.named_predictors()],
            }
            for i in batch
        ]

    class Propose:
        def __init__(self, **kw):
            rows = kw["dataset_with_feedback"]
            if [r["inputs"]["id"] for r in rows] != batches[-1] or any(
                r["feedback"] != "fixture" for r in rows
            ):
                raise ValueError("trace routing mismatch")

        def compile(self):
            return {"new_instruction": str(len(batches)), "module_output": {}, "kb_info": {}}

    supplied = ec.get_optimizers()
    with (
        patch.object(runner, "get_optimizers", return_value=supplied),
        patch.object(gepa_utils, "bootstrap_trace_data", bootstrap),
        patch.object(core, "ProposeNewInstructionModule", Propose),
        patch.object(core.GEPA, "compile", inspect_compile),
    ):
        runner.run_experiment_and_write_results_actual(**args, lm_config=lm)
    ((engine, best),) = observed
    state = engine.gepa_state
    trace = state.full_program_trace
    winner = state.program_candidates.index(best)
    if (
        state.per_program_tracked_scores[winner] != max(state.per_program_tracked_scores)
        or not state.is_consistent()
    ):
        raise ValueError("inconsistent candidate selection")
    launcher = supplied[args["opt_idx"]][1].langProBe_configs
    if launcher != {**cfg["launcher"], "launch_arbor": False}:
        raise ValueError("unexpected launcher overrides")
    # Reconcile every call, including rejected proposals and merged minibatches.
    total = val
    routes = []
    for row in trace:
        if total >= spec["max_metric_calls"]:
            raise ValueError("extra iteration beyond threshold")
        merged = bool(row.get("merged"))
        if merged:
            if not params["use_merge"] or len(row["subsample_ids"]) != 5:
                raise ValueError("invalid merge batch")
            routes.append(row["merged_entities"])
        else:
            routes.append([row["selected_program_candidate"], row["predictor_to_update_id"]])
            if ("new_program_idx" in row) != (
                sum(row["new_subsample_scores"]) > sum(row["subsample_scores"])
            ):
                raise ValueError("proposal acceptance mismatch")
        total += len(row["subsample_ids"]) * (1 if merged else 2)
        if "new_program_idx" in row:
            total += val
    if total != state.total_num_evals or total < spec["max_metric_calls"]:
        raise ValueError("evaluation accounting mismatch")
    return {
        "launch_arbor": launcher["launch_arbor"],
        "route_hash": hashlib.sha256(json.dumps([routes, batches]).encode()).hexdigest(),
        "reflections": len(batches),
        "merge_attempts": sum(bool(t.get("invoked_merge")) for t in trace),
        "merged": sum(bool(t.get("merged")) for t in trace),
        "programs": len(state.program_candidates),
        "winner": winner,
        "evals": state.total_num_evals,
        "over_threshold": state.total_num_evals - spec["max_metric_calls"],
    }
