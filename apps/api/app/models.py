"""Core data models for LoopForge platform.

Project → OptimizationTask → Run → Candidate (hierarchy)
Artifact & ArtifactVersion (versioned Prompt/Skills)
Dataset & TestCase (evaluation data)
Execution & Trace (runtime records)
MetricDefinition & MetricResult (scoring)
Reflection, Checkpoint, Report (loop artifacts)
"""

from datetime import datetime
from enum import Enum
from typing import Optional

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, relationship

from apps.api.app.core.database import Base


# ── Enums ──────────────────────────────────────────────────────────────────────

class ArtifactType(str, Enum):
    PROMPT = "prompt"
    SKILL = "skill"


class TaskStatus(str, Enum):
    DRAFT = "draft"
    READY = "ready"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunPhase(str, Enum):
    CREATED = "created"
    VALIDATING = "validating"
    BASELINE = "baseline"
    EVALUATING = "evaluating"
    FAILURE_ANALYSIS = "failure_analysis"
    REFLECTING = "reflecting"
    MUTATING = "mutating"
    CANDIDATE_EVALUATION = "candidate_evaluation"
    PARETO_SELECTION = "pareto_selection"
    REGRESSION = "regression"
    REPORTING = "reporting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"


class CandidateStatus(str, Enum):
    GENERATED = "generated"
    EVALUATING = "evaluating"
    PASSED = "passed"
    FILTERED = "filtered"
    ELIMINATED = "eliminated"


class CaseType(str, Enum):
    SEED = "seed"            # user-provided
    DERIVED = "derived"      # platform-generated from seed
    OBSERVATION = "observation"  # low-confidence, observation set


class MetricDirection(str, Enum):
    HIGHER_BETTER = "higher_better"
    LOWER_BETTER = "lower_better"


# ── Project ────────────────────────────────────────────────────────────────────

class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = Column(String(200), nullable=False)
    description: Mapped[Optional[str]] = Column(Text, nullable=True)

    # Adapter configuration — stored as JSON for flexibility
    adapter_type: Mapped[str] = Column(String(50), nullable=False, default="http_api")
    adapter_config: Mapped[dict] = Column(JSON, nullable=False, default=dict)

    # Target model configuration (the model being optimized, not the GEPA model)
    target_model_provider: Mapped[Optional[str]] = Column(String(50), nullable=True)
    target_model_name: Mapped[Optional[str]] = Column(String(100), nullable=True)
    target_model_config: Mapped[Optional[dict]] = Column(JSON, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)
    updated_at: Mapped[datetime] = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    tasks: Mapped[list["OptimizationTask"]] = relationship("OptimizationTask", back_populates="project")


# ── OptimizationTask ───────────────────────────────────────────────────────────

class OptimizationTask(Base):
    __tablename__ = "optimization_tasks"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = Column(Integer, ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = Column(String(200), nullable=False)
    artifact_type: Mapped[ArtifactType] = Column(SAEnum(ArtifactType), nullable=False)
    optimization_goal: Mapped[Optional[str]] = Column(Text, nullable=True)
    status: Mapped[TaskStatus] = Column(SAEnum(TaskStatus), default=TaskStatus.DRAFT, nullable=False)

    # Snapshot of project config at creation time (frozen per D44)
    config_snapshot: Mapped[dict] = Column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)
    updated_at: Mapped[datetime] = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    project: Mapped[Project] = relationship("Project", back_populates="tasks")
    runs: Mapped[list["Run"]] = relationship("Run", back_populates="task")
    artifacts: Mapped[list["Artifact"]] = relationship("Artifact", back_populates="task")


# ── Run ────────────────────────────────────────────────────────────────────────

class Run(Base):
    __tablename__ = "runs"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = Column(Integer, ForeignKey("optimization_tasks.id"), nullable=False)
    run_label: Mapped[str] = Column(String(100), nullable=False)

    # Frozen run configuration (per D45)
    run_config: Mapped[dict] = Column(JSON, nullable=False, default=dict)

    # Starting artifact version for this run
    start_artifact_version_id: Mapped[Optional[int]] = Column(
        Integer, ForeignKey("artifact_versions.id"), nullable=True
    )

    phase: Mapped[RunPhase] = Column(SAEnum(RunPhase), default=RunPhase.CREATED, nullable=False)
    current_round: Mapped[int] = Column(Integer, default=0, nullable=False)
    max_rounds: Mapped[int] = Column(Integer, default=6, nullable=False)

    # Budget tracking
    tokens_consumed: Mapped[int] = Column(Integer, default=0, nullable=False)
    elapsed_seconds: Mapped[float] = Column(Float, default=0.0, nullable=False)

    stop_reason: Mapped[Optional[str]] = Column(String(200), nullable=True)

    started_at: Mapped[Optional[datetime]] = Column(DateTime, nullable=True)
    completed_at: Mapped[Optional[datetime]] = Column(DateTime, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    task: Mapped[OptimizationTask] = relationship("OptimizationTask", back_populates="runs")
    start_artifact_version: Mapped[Optional["ArtifactVersion"]] = relationship(
        "ArtifactVersion", foreign_keys=[start_artifact_version_id]
    )
    candidates: Mapped[list["Candidate"]] = relationship("Candidate", back_populates="run")
    checkpoints: Mapped[list["Checkpoint"]] = relationship("Checkpoint", back_populates="run")
    reports: Mapped[list["Report"]] = relationship("Report", back_populates="run")


# ── Artifact & ArtifactVersion ─────────────────────────────────────────────────

class Artifact(Base):
    """A Prompt or SKILL.md that is the subject of optimization."""
    __tablename__ = "artifacts"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = Column(Integer, ForeignKey("optimization_tasks.id"), nullable=False)
    artifact_type: Mapped[ArtifactType] = Column(SAEnum(ArtifactType), nullable=False)
    content_hash: Mapped[str] = Column(String(64), nullable=False)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    task: Mapped[OptimizationTask] = relationship("OptimizationTask", back_populates="artifacts")
    versions: Mapped[list["ArtifactVersion"]] = relationship("ArtifactVersion", back_populates="artifact")


class ArtifactVersion(Base):
    """An immutable version of a Prompt or SKILL.md."""
    __tablename__ = "artifact_versions"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    artifact_id: Mapped[int] = Column(Integer, ForeignKey("artifacts.id"), nullable=False)
    version_label: Mapped[str] = Column(String(50), nullable=False)
    content: Mapped[str] = Column(Text, nullable=False)
    parent_version_id: Mapped[Optional[int]] = Column(
        Integer, ForeignKey("artifact_versions.id"), nullable=True
    )
    mutation_strategy: Mapped[Optional[str]] = Column(String(100), nullable=True)
    change_summary: Mapped[Optional[str]] = Column(Text, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    artifact: Mapped[Artifact] = relationship("Artifact", back_populates="versions")
    parent_version: Mapped[Optional["ArtifactVersion"]] = relationship(
        "ArtifactVersion", remote_side=[id], backref="child_versions"
    )


# ── Dataset & TestCase ─────────────────────────────────────────────────────────

class Dataset(Base):
    __tablename__ = "datasets"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = Column(Integer, ForeignKey("optimization_tasks.id"), nullable=False)
    name: Mapped[str] = Column(String(200), nullable=False)
    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    test_cases: Mapped[list["TestCase"]] = relationship("TestCase", back_populates="dataset")


class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    dataset_id: Mapped[int] = Column(Integer, ForeignKey("datasets.id"), nullable=False)
    case_type: Mapped[CaseType] = Column(SAEnum(CaseType), default=CaseType.SEED, nullable=False)

    # The user question / input
    question: Mapped[str] = Column(Text, nullable=False)

    # Expected answer — user-provided or derived
    expected_answer: Mapped[Optional[str]] = Column(Text, nullable=True)

    # Structured evaluation metadata (auto-inferred per D13)
    inferred_intent: Mapped[Optional[str]] = Column(String(200), nullable=True)
    inferred_target_fields: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    inferred_tool_params: Mapped[Optional[dict]] = Column(JSON, nullable=True)

    # Confidence level for auto-inferred metadata (0.0 - 1.0)
    confidence: Mapped[float] = Column(Float, default=1.0, nullable=False)

    # Derivative lineage
    parent_case_id: Mapped[Optional[int]] = Column(Integer, ForeignKey("test_cases.id"), nullable=True)

    # Weight in scoring
    weight: Mapped[float] = Column(Float, default=1.0, nullable=False)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    dataset: Mapped[Dataset] = relationship("Dataset", back_populates="test_cases")
    parent_case: Mapped[Optional["TestCase"]] = relationship("TestCase", remote_side=[id])


# ── Execution & Trace ──────────────────────────────────────────────────────────

class Execution(Base):
    """Records the output of running one artifact version against one test case."""
    __tablename__ = "executions"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    artifact_version_id: Mapped[int] = Column(Integer, ForeignKey("artifact_versions.id"), nullable=False)
    test_case_id: Mapped[int] = Column(Integer, ForeignKey("test_cases.id"), nullable=False)

    answer: Mapped[Optional[str]] = Column(Text, nullable=True)
    latency_ms: Mapped[Optional[float]] = Column(Float, nullable=True)
    input_tokens: Mapped[Optional[int]] = Column(Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = Column(Integer, nullable=True)
    error_message: Mapped[Optional[str]] = Column(Text, nullable=True)
    is_error: Mapped[bool] = Column(Boolean, default=False, nullable=False)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    trace: Mapped[Optional["Trace"]] = relationship("Trace", back_populates="execution", uselist=False)


class Trace(Base):
    """Structured execution trace — required for Skills optimization (D37)."""
    __tablename__ = "traces"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = Column(
        Integer, ForeignKey("executions.id"), unique=True, nullable=False
    )

    intent: Mapped[Optional[str]] = Column(String(200), nullable=True)
    tool_calls: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    field_mappings: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    steps: Mapped[Optional[dict]] = Column(JSON, nullable=True)

    execution: Mapped[Execution] = relationship("Execution", back_populates="trace")


# ── Metric Definition & Result ─────────────────────────────────────────────────

class MetricDefinition(Base):
    __tablename__ = "metric_definitions"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    name: Mapped[str] = Column(String(100), nullable=False)
    direction: Mapped[MetricDirection] = Column(SAEnum(MetricDirection), nullable=False)
    weight: Mapped[float] = Column(Float, default=1.0, nullable=False)
    is_hard_constraint: Mapped[bool] = Column(Boolean, default=False, nullable=False)
    threshold: Mapped[Optional[float]] = Column(Float, nullable=True)
    config: Mapped[Optional[dict]] = Column(JSON, nullable=True)


class MetricResult(Base):
    __tablename__ = "metric_results"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = Column(Integer, ForeignKey("executions.id"), nullable=False)
    metric_definition_id: Mapped[int] = Column(Integer, ForeignKey("metric_definitions.id"), nullable=False)
    score: Mapped[float] = Column(Float, nullable=False)
    detail: Mapped[Optional[dict]] = Column(JSON, nullable=True)


# ── Reflection ─────────────────────────────────────────────────────────────────

class Reflection(Base):
    __tablename__ = "reflections"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    round_number: Mapped[int] = Column(Integer, nullable=False)
    parent_candidate_id: Mapped[Optional[int]] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )

    failure_clusters: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    root_cause_analysis: Mapped[Optional[str]] = Column(Text, nullable=True)
    improvement_suggestions: Mapped[Optional[dict]] = Column(JSON, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)


# ── Candidate ──────────────────────────────────────────────────────────────────

class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    artifact_version_id: Mapped[int] = Column(Integer, ForeignKey("artifact_versions.id"), nullable=False)
    parent_candidate_id: Mapped[Optional[int]] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )
    round_number: Mapped[int] = Column(Integer, nullable=False)

    mutation_strategy: Mapped[str] = Column(String(100), nullable=False)
    is_pareto_optimal: Mapped[bool] = Column(Boolean, default=False, nullable=False)
    status: Mapped[CandidateStatus] = Column(SAEnum(CandidateStatus), default=CandidateStatus.GENERATED, nullable=False)

    composite_score: Mapped[Optional[float]] = Column(Float, nullable=True)
    scores: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    passed_constraints: Mapped[bool] = Column(Boolean, default=True, nullable=False)
    regression_passed: Mapped[Optional[bool]] = Column(Boolean, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    run: Mapped[Run] = relationship("Run", back_populates="candidates")
    artifact_version: Mapped[ArtifactVersion] = relationship("ArtifactVersion")
    parent_candidate: Mapped[Optional["Candidate"]] = relationship(
        "Candidate", remote_side=[id], backref="child_candidates"
    )


# ── Checkpoint ─────────────────────────────────────────────────────────────────

class Checkpoint(Base):
    __tablename__ = "checkpoints"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    round_number: Mapped[int] = Column(Integer, nullable=False)
    phase: Mapped[RunPhase] = Column(SAEnum(RunPhase), nullable=False)
    idempotency_key: Mapped[str] = Column(String(100), nullable=False, unique=True)
    state: Mapped[dict] = Column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    run: Mapped[Run] = relationship("Run", back_populates="checkpoints")


# ── Report ─────────────────────────────────────────────────────────────────────

class Report(Base):
    __tablename__ = "reports"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    recommended_candidate_id: Mapped[Optional[int]] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )

    summary: Mapped[Optional[str]] = Column(Text, nullable=True)
    metric_trends: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    candidate_comparison: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    resource_consumption: Mapped[Optional[dict]] = Column(JSON, nullable=True)
    stop_reason_detail: Mapped[Optional[str]] = Column(Text, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    run: Mapped[Run] = relationship("Run", back_populates="reports")
    recommended_candidate: Mapped[Optional[Candidate]] = relationship("Candidate")


# ── RunLog ─────────────────────────────────────────────────────────────────────

class RunLog(Base):
    """A single log entry emitted during an optimization run (for the UI console)."""
    __tablename__ = "run_logs"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    phase: Mapped[Optional[str]] = Column(String(50), nullable=True)
    message: Mapped[str] = Column(Text, nullable=False)
    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)
