"""Comprehensive test suite for remaining modules.

Covers:
- CaseDeriver (synonym, style, term, boundary variants)
- RunController (pause/resume/checkpoint)
- ProgressEmitter (SSE events)
- MockSkillAdapter (tool calls, field mappings)
- HttpAdapter (config parsing)
- ReportGenerator (full report)
"""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.core.database import Base
from apps.api.app.models import (
    ArtifactType,
    CaseType,
    Dataset,
    OptimizationTask,
    Project,
    Run,
    TaskStatus,
)
from apps.api.app.models import TestCase as EvaluationCase


def test_case_deriver():
    """Test the test case derivation module."""
    print("\n=== Case Deriver Test ===")
    from packages.evaluation.case_deriver import CaseDeriver

    deriver = CaseDeriver(max_derived_per_seed=8)

    # Test with a bond market question
    question = "210205.IB的中介成交笔数是多少"
    expected = "intermediary_trade_count"

    cases = deriver.derive(
        question,
        expected,
        inferred_intent="query_trade_data",
        inferred_target_fields={"field": "intermediary_trade_count"},
    )

    print("  Seed: " + question)
    print("  Derived cases: " + str(len(cases)))

    # Check categories
    synonyms = [c for c in cases if c.derivation_method == "synonym"]
    styles = [c for c in cases if c.derivation_method == "style"]
    terms = [c for c in cases if c.derivation_method == "term_substitution"]
    boundaries = [c for c in cases if c.derivation_method.startswith("boundary")]

    print("  Synonyms: " + str(len(synonyms)))
    print("  Styles: " + str(len(styles)))
    print("  Terms: " + str(len(terms)))
    print("  Boundaries: " + str(len(boundaries)))

    for c in cases[:3]:
        print(
            "    ["
            + c.derivation_method
            + " confidence="
            + str(c.confidence)
            + "] "
            + c.question[:60]
        )

    # Verify confidence tiers
    high_conf = [c for c in cases if c.confidence >= 0.7]
    low_conf = [c for c in cases if c.confidence < 0.7]
    print("  High confidence (>=0.7): " + str(len(high_conf)))
    print("  Low confidence (<0.7): " + str(len(low_conf)))

    # Verify metadata inheritance
    for c in cases:
        assert c.expected_answer == expected, "Expected answer not inherited"
        assert c.inferred_intent == "query_trade_data", "Intent not inherited"

    assert len(cases) > 0, "Should generate at least 1 case"
    assert len(high_conf) > 0, "Should have high-confidence cases"
    print("  [OK] Case deriver working")


def test_case_deriver_service():
    """Test the CaseDeriverService with database."""
    print("\n=== Case Deriver Service Test ===")
    engine = create_engine("sqlite:///./test_deriver.db", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()

    try:
        project = Project(name="Test", adapter_type="mock", adapter_config={})
        db.add(project)
        db.commit()

        task = OptimizationTask(
            project_id=project.id,
            name="Test",
            artifact_type=ArtifactType.PROMPT,
            status=TaskStatus.DRAFT,
        )
        db.add(task)
        db.commit()

        dataset = Dataset(task_id=task.id, name="Test")
        db.add(dataset)
        db.flush()

        seed = EvaluationCase(
            dataset_id=dataset.id,
            case_type=CaseType.SEED,
            question="测试问题",
            expected_answer="test_answer",
            confidence=1.0,
        )
        db.add(seed)
        db.commit()

        from packages.evaluation.case_deriver import CaseDeriverService

        service = CaseDeriverService()
        stats = service.derive_from_seeds(db, dataset.id)

        print("  Seeds processed: " + str(stats["seeds_processed"]))
        print("  Derived: " + str(stats["derived"]))
        print("  Observation: " + str(stats["observation"]))

        # Verify cases were created
        all_cases = db.query(EvaluationCase).filter(EvaluationCase.dataset_id == dataset.id).all()
        print("  Total cases in dataset: " + str(len(all_cases)))
        assert len(all_cases) > 1, "Should have seed + derived cases"
        print("  [OK] Case deriver service working")
    finally:
        db.close()
        engine.dispose()
        try:
            os.remove("./test_deriver.db")
        except PermissionError:
            pass


async def _run_progress_emitter_scenario():
    """Test the SSE progress emitter."""
    print("\n=== Progress Emitter Test ===")
    from packages.loop_core.progress import ProgressEmitter

    emitter = ProgressEmitter()

    # Subscribe
    queue = emitter.subscribe(1)
    assert len(emitter._subscribers.get(1, [])) == 1
    print("  Subscriber count: 1")

    # Emit event
    await emitter.emit_phase(1, "baseline", "Starting baseline", round_num=0, max_rounds=6)

    # Receive event
    data = queue.get_nowait()
    event = json.loads(data)
    print("  Event phase: " + event["phase"])
    print("  Event message: " + event["message"])
    assert event["phase"] == "baseline"
    assert event["run_id"] == 1

    # Unsubscribe
    emitter.unsubscribe(1, queue)
    assert len(emitter._subscribers.get(1, [])) == 0
    print("  Subscriber removed")

    print("  [OK] Progress emitter working")


def test_progress_emitter():
    """Run the async SSE scenario without requiring a pytest plugin."""
    asyncio.run(_run_progress_emitter_scenario())


def test_run_controller():
    """Test the RunController for pause/resume/checkpoint."""
    print("\n=== Run Controller Test ===")
    engine = create_engine("sqlite:///./test_controller.db", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    # Create a test run
    db = SessionLocal()
    try:
        project = Project(name="Test", adapter_type="mock", adapter_config={})
        db.add(project)
        db.commit()
        task = OptimizationTask(
            project_id=project.id,
            name="Test",
            artifact_type=ArtifactType.PROMPT,
            status=TaskStatus.DRAFT,
        )
        db.add(task)
        db.commit()
        run = Run(task_id=task.id, run_label="Test", max_rounds=3)
        db.add(run)
        db.commit()
        run_id = run.id
    finally:
        db.close()

    from packages.loop_core.controller import RunController

    controller = RunController(SessionLocal, run_id)

    # Test not paused initially
    assert not controller.is_paused()
    print("  Initial: not paused")

    # Test checkpoint save
    ck_id = controller.save_checkpoint(1, "baseline", {"test": "data"})
    assert ck_id > 0
    print("  Checkpoint saved: id=" + str(ck_id))

    # Test checkpoint load
    ck = controller.load_latest_checkpoint()
    assert ck is not None
    assert ck["round_number"] == 1
    assert ck["phase"] == "baseline"
    print("  Checkpoint loaded: round=" + str(ck["round_number"]) + " phase=" + ck["phase"])

    # Test pause
    controller.mark_paused()
    assert controller.is_paused()
    print("  Paused: yes")

    # Test resume
    controller.mark_resumed()
    assert not controller.is_paused()
    print("  Resumed: not paused")

    print("  [OK] Run controller working")

    engine.dispose()
    try:
        os.remove("./test_controller.db")
    except PermissionError:
        pass


async def _run_mock_skill_adapter_scenario():
    """Test the MockSkillAdapter with tool calls and field mappings."""
    print("\n=== Mock Skill Adapter Test ===")
    from packages.adapters.mock_skill_adapter import MockSkillAdapter
    from packages.adapters.protocol import AdapterRequest

    adapter = MockSkillAdapter(failure_rate=0.0, field_mapping_error_rate=0.0)

    # Test capabilities
    caps = adapter.capabilities
    print("  tool_calls: " + str(caps["tool_calls"]))
    print("  traces: " + str(caps["traces"]))
    print("  field_mappings: " + str(caps["field_mappings"]))
    assert caps["tool_calls"]
    assert caps["traces"]

    # Test bond trade query
    req = AdapterRequest(
        run_id="1",
        case_id="1",
        artifact_type="skill",
        artifact_content="test",
        input={"question": "210205.IB的中介成交笔数"},
    )
    resp = await adapter.execute(req)

    print("  Answer: " + (resp.answer or "")[:60])
    assert resp.trace is not None, "Should have trace"
    assert len(resp.trace.tool_calls) > 0, "Should have tool calls"
    print("  Tool: " + resp.trace.tool_calls[0]["tool"])
    print("  Intent: " + str(resp.trace.intent))
    print("  Field mappings: " + str(len(resp.trace.field_mappings)))

    # Test with field mapping error
    adapter2 = MockSkillAdapter(failure_rate=0.0, field_mapping_error_rate=1.0)
    resp2 = await adapter2.execute(req)
    assert resp2.trace is not None
    # Check that field mapping has low confidence
    if resp2.trace.field_mappings:
        print(
            "  Field mapping confidence: "
            + str(resp2.trace.field_mappings[0].get("confidence", "N/A"))
        )

    print("  [OK] Mock skill adapter working")


def test_mock_skill_adapter():
    """Run the async skill scenario without requiring a pytest plugin."""
    asyncio.run(_run_mock_skill_adapter_scenario())


def test_http_adapter_config():
    """Test HTTP adapter configuration parsing."""
    print("\n=== HTTP Adapter Config Test ===")
    from packages.adapters.http_adapter import HttpAdapterConfig

    config = HttpAdapterConfig(
        url="http://example.com/api",
        method="POST",
        headers={"X-Custom": "value"},
        auth_header="Authorization",
        auth_value="Bearer token123",
        response_answer_path="data.answer",
        response_trace_path="data.trace",
        response_usage_path="data.usage",
    )

    assert config.url == "http://example.com/api"
    assert "Authorization" in config.headers
    assert config.headers["Authorization"] == "Bearer token123"
    print("  URL: " + config.url)
    print("  Auth header: present")
    print("  Answer path: " + config.response_answer_path)
    print("  [OK] HTTP adapter config working")


def test_report_generator_full():
    """Test full report generation."""
    print("\n=== Report Generator Full Test ===")
    from packages.reporting.report_generator import ReportData, ReportGenerator

    gen = ReportGenerator()
    data = ReportData(
        run_id=1,
        task_name="债券智能问答优化",
        artifact_type="prompt",
        optimization_goal="用户换一种表达方式时正确映射字段",
        baseline_version="v1.0",
        baseline_score=0.72,
        recommended_version="v3.4",
        recommended_score=0.88,
        improvement=0.16,
        total_rounds=3,
        total_candidates=12,
        pareto_candidates=3,
        metric_trends=[
            {"round": 1, "accuracy": 0.72, "best_candidate": 0.78},
            {"round": 2, "accuracy": 0.78, "best_candidate": 0.84},
            {"round": 3, "accuracy": 0.84, "best_candidate": 0.88},
        ],
        candidate_comparison=[
            {"id": "C-24", "strategy": "local_repair", "score": 0.88, "pareto": True},
            {"id": "C-21", "strategy": "global_rewrite", "score": 0.85, "pareto": True},
        ],
        total_tokens=50000,
        total_time_seconds=120.0,
        stop_reason="max_rounds_reached",
        stop_reason_detail="达到最大迭代轮数",
    )

    report = gen.generate(data)

    assert report["summary"]["verdict"] == "recommended"
    assert report["baseline"]["composite_score"] == 0.72
    assert report["recommendation"]["composite_score"] == 0.88
    assert report["recommendation"]["improvement_vs_baseline"] == 0.16
    assert len(report["iterations"]) == 3
    assert len(report["candidates"]) == 2

    print("  Summary: " + report["summary"]["verdict"])
    print("  Improvement: +" + str(int(report["summary"]["improvement"] * 100)) + "%")
    print("  Iterations: " + str(len(report["iterations"])))
    print("  Candidates in report: " + str(len(report["candidates"])))
    print("  [OK] Report generator working")


def test_pareto_edge_cases():
    """Test Pareto selector with edge cases."""
    print("\n=== Pareto Edge Cases Test ===")
    from packages.gepa_optimizer.pareto import CandidateScore, ParetoSelector

    selector = ParetoSelector()

    # Single candidate
    single = [CandidateScore(candidate_id=1, scores={"accuracy": 0.9})]
    directions = {"accuracy": "higher_better"}
    result = selector.select_pareto_front(single, directions)
    assert len(result) == 1
    print("  Single candidate: Pareto front size = 1")

    # All identical
    identical = [
        CandidateScore(candidate_id=1, scores={"a": 0.5, "b": 0.5}),
        CandidateScore(candidate_id=2, scores={"a": 0.5, "b": 0.5}),
    ]
    result = selector.select_pareto_front(identical, {"a": "higher_better", "b": "higher_better"})
    assert len(result) == 2, "Identical candidates should both be on frontier"
    print("  Identical candidates: both on frontier")

    # One dominates all
    dominated = [
        CandidateScore(candidate_id=1, scores={"a": 1.0, "b": 1.0}),
        CandidateScore(candidate_id=2, scores={"a": 0.5, "b": 0.5}),
        CandidateScore(candidate_id=3, scores={"a": 0.3, "b": 0.3}),
    ]
    result = selector.select_pareto_front(dominated, {"a": "higher_better", "b": "higher_better"})
    assert len(result) == 1, "Only the best should be on frontier"
    assert result[0].candidate_id == 1
    print("  Clear dominance: only best on frontier")

    # Composite score computation
    selector.compute_composite_score(dominated[0], {"a": 0.6, "b": 0.4})
    assert dominated[0].composite_score == 1.0
    print("  Composite score: 1.0")

    print("  [OK] Pareto edge cases working")


async def main():
    print("=" * 60)
    print("  LoopForge MVP — Comprehensive Test Suite")
    print("=" * 60)

    test_case_deriver()
    test_case_deriver_service()
    await test_progress_emitter()
    test_run_controller()
    await test_mock_skill_adapter()
    test_http_adapter_config()
    test_report_generator_full()
    test_pareto_edge_cases()

    print("\n" + "=" * 60)
    print("  ALL TESTS PASSED")
    print("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
