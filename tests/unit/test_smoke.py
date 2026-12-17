"""Quick smoke test: verify project structure, imports, and DB models work.

No LLM API key required. Tests the infrastructure without running GEPA.

Run: python -m tests.unit.test_smoke
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from apps.api.app.core.database import Base
from apps.api.app.models import (
    Artifact,
    ArtifactType,
    ArtifactVersion,
    Candidate,
    CaseType,
    Checkpoint,
    Dataset,
    Execution,
    MetricDefinition,
    MetricDirection,
    MetricResult,
    OptimizationTask,
    Project,
    Reflection,
    Report,
    Run,
    RunPhase,
    TaskStatus,
    Trace,
)
from apps.api.app.models import TestCase as EvaluationCase
from packages.adapters.mock_adapter import MockAdapter
from packages.adapters.protocol import AdapterRequest
from packages.artifact_strategies.prompt_strategy import PromptStrategy
from packages.artifact_strategies.skill_strategy import SkillStrategy
from packages.evaluation.metrics import EvaluationConfig, MetricCalculator
from packages.gepa_optimizer.pareto import CandidateScore, ParetoSelector
from packages.loop_core.budget import BudgetConfig, BudgetTracker
from packages.loop_core.state_machine import LoopContext, LoopOrchestrator, LoopPhase
from packages.reporting.report_generator import ReportData, ReportGenerator


def test_db_models():
    """Test that all DB models can be created and queried."""
    print("\n=== DB Models Test ===")
    engine = create_engine("sqlite:///./test_smoke.db", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db: Session = SessionLocal()

    try:
        # Create project
        p = Project(name="Smoke Test", adapter_type="mock", adapter_config={})
        db.add(p)
        db.commit()
        print(f"  [OK] Project created: id={p.id}")

        # Create task
        t = OptimizationTask(
            project_id=p.id,
            name="Test Task",
            artifact_type=ArtifactType.PROMPT,
            status=TaskStatus.DRAFT,
        )
        db.add(t)
        db.commit()
        print(f"  [OK] Task created: id={t.id}")

        # Create artifact + version
        a = Artifact(task_id=t.id, artifact_type=ArtifactType.PROMPT, content_hash="abc")
        db.add(a)
        db.flush()
        av = ArtifactVersion(artifact_id=a.id, version_label="v1.0", content="test prompt")
        db.add(av)
        db.commit()
        print(f"  [OK] Artifact version created: id={av.id}")

        # Create dataset + test cases
        ds = Dataset(task_id=t.id, name="Test DS")
        db.add(ds)
        db.flush()
        tc = EvaluationCase(
            dataset_id=ds.id,
            case_type=CaseType.SEED,
            question="test?",
            expected_answer="yes",
            confidence=1.0,
        )
        db.add(tc)
        db.commit()
        print(f"  [OK] Test case created: id={tc.id}")

        # Create run
        r = Run(task_id=t.id, run_label="Test Run", max_rounds=3, start_artifact_version_id=av.id)
        db.add(r)
        db.commit()
        print(f"  [OK] Run created: id={r.id}")

        # Create candidate
        c = Candidate(
            run_id=r.id, artifact_version_id=av.id, round_number=1, mutation_strategy="local_repair"
        )
        db.add(c)
        db.commit()
        print(f"  [OK] Candidate created: id={c.id}")

        # Create execution
        e = Execution(
            run_id=r.id,
            artifact_version_id=av.id,
            test_case_id=tc.id,
            answer="yes",
            latency_ms=100,
            input_tokens=50,
            output_tokens=10,
        )
        db.add(e)
        db.flush()
        tr = Trace(execution_id=e.id, intent="test", tool_calls=[{"tool": "x", "params": {}}])
        db.add(tr)
        db.commit()
        print("  [OK] Execution + Trace created")

        # Create metric definition + result
        md = MetricDefinition(
            run_id=r.id, name="accuracy", direction=MetricDirection.HIGHER_BETTER, weight=0.6
        )
        db.add(md)
        db.flush()
        mr = MetricResult(execution_id=e.id, metric_definition_id=md.id, score=0.85)
        db.add(mr)
        db.commit()
        print("  [OK] Metric definition + result created")

        # Create reflection
        ref = Reflection(run_id=r.id, round_number=1, root_cause_analysis="test analysis")
        db.add(ref)
        db.commit()
        print("  [OK] Reflection created")

        # Create checkpoint
        import uuid

        ck = Checkpoint(
            run_id=r.id,
            round_number=1,
            phase=RunPhase.BASELINE,
            idempotency_key=str(uuid.uuid4()),
            state={},
        )
        db.add(ck)
        db.commit()
        print("  [OK] Checkpoint created")

        # Create report
        rp = Report(run_id=r.id, summary="test report")
        db.add(rp)
        db.commit()
        print("  [OK] Report created")

        print("\n  All 14 model types created successfully!")

    finally:
        db.close()

    # Clean up test DB
    import os
    import time

    engine.dispose()
    time.sleep(0.1)
    try:
        os.remove("./test_smoke.db")
    except PermissionError:
        pass  # File may still be locked, ignore
    print("  Cleaned up test database")


async def _run_mock_adapter_scenario():
    """Test the Mock Adapter."""
    print("\n=== Mock Adapter Test ===")
    adapter = MockAdapter(failure_rate=0.0)
    req = AdapterRequest(
        run_id="test-1",
        case_id="case-1",
        artifact_type="prompt",
        artifact_content="test",
        input={"question": "钱扣了但是订单没成功"},
    )
    resp = await adapter.execute(req)
    print("  [OK] Answer:", resp.answer)
    print("  [OK] Trace intent:", resp.trace.intent if resp.trace else "N/A")
    print(f"  [OK] Latency: {resp.latency_ms:.1f}ms")

    # Test with failure
    adapter2 = MockAdapter(failure_rate=1.0)
    resp2 = await adapter2.execute(req)
    print("  [OK] Error response:", resp2.error)


def test_mock_adapter():
    """Run the async adapter scenario without requiring a pytest plugin."""
    asyncio.run(_run_mock_adapter_scenario())


def test_pareto():
    """Test Pareto selection."""
    print("\n=== Pareto Test ===")
    selector = ParetoSelector()
    candidates = [
        CandidateScore(candidate_id=1, scores={"accuracy": 0.9, "latency": 0.3, "tokens": 0.5}),
        CandidateScore(candidate_id=2, scores={"accuracy": 0.8, "latency": 0.2, "tokens": 0.4}),
        CandidateScore(candidate_id=3, scores={"accuracy": 0.7, "latency": 0.1, "tokens": 0.3}),
        CandidateScore(candidate_id=4, scores={"accuracy": 0.6, "latency": 0.4, "tokens": 0.6}),
    ]
    directions = {"accuracy": "higher_better", "latency": "lower_better", "tokens": "lower_better"}
    pareto = selector.select_pareto_front(candidates, directions)
    print("  Pareto front IDs:", [p.candidate_id for p in pareto])
    print("  Expected: 1, 2, 3 (4 is dominated by 2)")
    assert len(pareto) == 3, "Expected 3 Pareto-optimal candidates"
    print("  [OK] Pareto selection correct")


def test_metrics():
    """Test metric calculation."""
    print("\n=== Metrics Test ===")
    config = EvaluationConfig.default_prompt_config()
    valid, err = config.validate()
    print("  Config valid:", valid)
    assert valid, "Config should be valid: " + (err or "")

    acc = MetricCalculator.compute_accuracy("payment", "payment")
    print("  Exact match accuracy:", acc)
    assert acc == 1.0

    acc2 = MetricCalculator.compute_accuracy("payment received", "payment")
    print("  Contains accuracy:", acc2)
    assert acc2 == 0.8

    acc3 = MetricCalculator.compute_accuracy("wrong", "payment")
    print("  No match accuracy:", acc3)
    assert acc3 == 0.0
    print("  [OK] All accuracy checks passed")


def test_artifact_strategies():
    """Test Prompt and Skills parsing."""
    print("\n=== Artifact Strategies Test ===")
    prompt = "你是客服助手。\n# Role\n分类专家\n# Instructions\n请分类工单"
    ctx = PromptStrategy.parse(prompt)
    print("  Prompt sections:", list(ctx.sections.keys()))
    assert len(ctx.sections) > 0

    valid, err = PromptStrategy.validate_structure(prompt)
    print("  Prompt valid:", valid, err or "")
    assert valid

    skill = "name: test-skill\ndescription: Test skill\n# Tools\n- tool_a\n- tool_b\n# Steps\n1. Do X\n2. Do Y"
    sctx = SkillStrategy.parse(skill)
    print("  Skill name:", sctx.name)
    print("  Skill tools:", sctx.tools)
    print("  Skill steps:", sctx.steps)
    assert sctx.name == "test-skill"
    assert len(sctx.tools) == 2
    assert len(sctx.steps) == 2
    print("  [OK] Artifact strategies working")


def test_loop_state_machine():
    """Test the Loop state machine."""
    print("\n=== Loop State Machine Test ===")
    from packages.loop_core.state_machine import OptimizerStrategy

    class DummyStrategy(OptimizerStrategy):
        async def validate(self, ctx):
            pass

        async def run_baseline(self, ctx):
            pass

        async def evaluate(self, ctx):
            ctx.best_score = 0.8

        async def analyze_failures(self, ctx):
            pass

        async def reflect(self, ctx):
            pass

        async def mutate(self, ctx):
            pass

        async def evaluate_candidates(self, ctx):
            pass

        async def pareto_select(self, ctx):
            pass

        async def regression_test(self, ctx):
            pass

        async def generate_report(self, ctx):
            pass

    orchestrator = LoopOrchestrator(DummyStrategy())
    ctx = LoopContext(run_id=1, max_rounds=3)

    # Test phase transitions
    assert ctx.phase == LoopPhase.CREATED
    next_p = orchestrator.next_phase(ctx)
    print("  CREATED ->", next_p.value)
    assert next_p == LoopPhase.VALIDATING

    ctx.phase = LoopPhase.REGRESSION
    ctx.current_round = 0
    next_p = orchestrator.next_phase(ctx)
    print("  REGRESSION (round 0) ->", next_p.value)
    assert next_p == LoopPhase.FAILURE_ANALYSIS  # start new round

    # Test stop conditions
    ctx.current_round = 3
    ctx.max_rounds = 3
    assert not orchestrator.should_continue(ctx)
    print("  [OK] Stop condition: max rounds reached")

    ctx.current_round = 0
    ctx.rounds_without_improvement = 3
    assert not orchestrator.should_continue(ctx)
    print("  [OK] Stop condition: no improvement")

    print("  [OK] Loop state machine working")


def test_budget():
    """Test budget tracking."""
    print("\n=== Budget Test ===")
    config = BudgetConfig(max_rounds=5, max_tokens=10000, max_candidates_per_round=4)
    tracker = BudgetTracker(config)

    assert not tracker.is_exhausted()
    tracker.record_round()
    tracker.record_round()
    assert tracker.state.rounds_used == 2
    print("  Rounds used: 2/5")

    tracker.record_tokens(5000)
    tracker.record_tokens(6000)
    assert tracker.is_tokens_exhausted()
    print("  [OK] Tokens exhausted: 11000 > 10000")

    print("  [OK] Budget tracking working")


def test_report():
    """Test report generation."""
    print("\n=== Report Test ===")
    gen = ReportGenerator()
    data = ReportData(
        run_id=1,
        task_name="Test",
        artifact_type="prompt",
        optimization_goal="Improve accuracy",
        baseline_version="v1.0",
        baseline_score=0.72,
        recommended_version="v3.2",
        recommended_score=0.88,
        improvement=0.16,
        total_rounds=3,
        total_candidates=12,
        pareto_candidates=3,
        total_tokens=50000,
        total_time_seconds=120.0,
        stop_reason="max_rounds_reached",
    )
    report = gen.generate(data)
    print("  Summary:", report["summary"]["verdict"])
    print("  Improvement: +%.1f%%" % (report["summary"]["improvement"] * 100))
    assert report["summary"]["verdict"] == "recommended"
    print("  [OK] Report generation working")


async def main():
    print("=" * 60)
    print("  LoopForge MVP — Smoke Test Suite")
    print("=" * 60)

    test_db_models()
    await test_mock_adapter()
    test_pareto()
    test_metrics()
    test_artifact_strategies()
    test_loop_state_machine()
    test_budget()
    test_report()

    print("\n" + "=" * 60)
    print("  ALL TESTS PASSED")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
