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
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy import Enum as SAEnum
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
    description: Mapped[str | None] = Column(Text, nullable=True)

    # Adapter configuration — stored as JSON for flexibility
    adapter_type: Mapped[str] = Column(String(50), nullable=False, default="http_api")
    adapter_config: Mapped[dict] = Column(JSON, nullable=False, default=dict)

    # Target model configuration (the model being optimized, not the GEPA model)
    target_model_provider: Mapped[str | None] = Column(String(50), nullable=True)
    target_model_name: Mapped[str | None] = Column(String(100), nullable=True)
    target_model_config: Mapped[dict | None] = Column(JSON, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)
    updated_at: Mapped[datetime] = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)

    tasks: Mapped[list["OptimizationTask"]] = relationship("OptimizationTask", back_populates="project")


class IterationInput(Base):
    """Bind business inputs to a partition atomically with the iteration run."""

    __tablename__ = "iteration_inputs"
    project_id = Column(Integer, ForeignKey("projects.id"), primary_key=True)
    input_sha = Column(String(64), primary_key=True)
    partition = Column(String(20), nullable=False)
    seal = Column(String(64), nullable=False)


class IterationFamily(Base):
    """One partition per project and family, shared by simultaneous confirmations."""

    __tablename__ = "iteration_families"
    project_id = Column(Integer, ForeignKey("projects.id"), primary_key=True)
    family_sha = Column(String(64), primary_key=True)
    partition = Column(String(20), nullable=False)
    locked_count = Column(Integer, nullable=False, default=0)  # Reserved or dispatched cases.


# ── OptimizationTask ───────────────────────────────────────────────────────────

class OptimizationTask(Base):
    __tablename__ = "optimization_tasks"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[int] = Column(Integer, ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = Column(String(200), nullable=False)
    artifact_type: Mapped[ArtifactType] = Column(SAEnum(ArtifactType), nullable=False)
    optimization_goal: Mapped[str | None] = Column(Text, nullable=True)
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
    start_artifact_version_id: Mapped[int | None] = Column(
        Integer, ForeignKey("artifact_versions.id"), nullable=True
    )

    phase: Mapped[RunPhase] = Column(SAEnum(RunPhase), default=RunPhase.CREATED, nullable=False)
    current_round: Mapped[int] = Column(Integer, default=0, nullable=False)
    max_rounds: Mapped[int] = Column(Integer, default=6, nullable=False)

    # Budget tracking
    tokens_consumed: Mapped[int] = Column(Integer, default=0, nullable=False)
    elapsed_seconds: Mapped[float] = Column(Float, default=0.0, nullable=False)

    stop_reason: Mapped[str | None] = Column(String(200), nullable=True)

    started_at: Mapped[datetime | None] = Column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = Column(DateTime, nullable=True)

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
    parent_version_id: Mapped[int | None] = Column(
        Integer, ForeignKey("artifact_versions.id"), nullable=True
    )
    mutation_strategy: Mapped[str | None] = Column(String(100), nullable=True)
    change_summary: Mapped[str | None] = Column(Text, nullable=True)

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
    expected_answer: Mapped[str | None] = Column(Text, nullable=True)

    # Structured evaluation metadata (auto-inferred per D13)
    inferred_intent: Mapped[str | None] = Column(String(200), nullable=True)
    inferred_target_fields: Mapped[dict | None] = Column(JSON, nullable=True)
    inferred_tool_params: Mapped[dict | None] = Column(JSON, nullable=True)

    # Confidence level for auto-inferred metadata (0.0 - 1.0)
    confidence: Mapped[float] = Column(Float, default=1.0, nullable=False)

    # Derivative lineage
    parent_case_id: Mapped[int | None] = Column(Integer, ForeignKey("test_cases.id"), nullable=True)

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

    answer: Mapped[str | None] = Column(Text, nullable=True)
    latency_ms: Mapped[float | None] = Column(Float, nullable=True)
    input_tokens: Mapped[int | None] = Column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = Column(Integer, nullable=True)
    error_message: Mapped[str | None] = Column(Text, nullable=True)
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

    intent: Mapped[str | None] = Column(String(200), nullable=True)
    tool_calls: Mapped[dict | None] = Column(JSON, nullable=True)
    field_mappings: Mapped[dict | None] = Column(JSON, nullable=True)
    steps: Mapped[dict | None] = Column(JSON, nullable=True)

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
    threshold: Mapped[float | None] = Column(Float, nullable=True)
    config: Mapped[dict | None] = Column(JSON, nullable=True)


class MetricResult(Base):
    __tablename__ = "metric_results"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = Column(Integer, ForeignKey("executions.id"), nullable=False)
    metric_definition_id: Mapped[int] = Column(Integer, ForeignKey("metric_definitions.id"), nullable=False)
    score: Mapped[float] = Column(Float, nullable=False)
    detail: Mapped[dict | None] = Column(JSON, nullable=True)


# ── Reflection ─────────────────────────────────────────────────────────────────

class Reflection(Base):
    __tablename__ = "reflections"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    round_number: Mapped[int] = Column(Integer, nullable=False)
    parent_candidate_id: Mapped[int | None] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )

    failure_clusters: Mapped[dict | None] = Column(JSON, nullable=True)
    root_cause_analysis: Mapped[str | None] = Column(Text, nullable=True)
    improvement_suggestions: Mapped[dict | None] = Column(JSON, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)


# ── Candidate ──────────────────────────────────────────────────────────────────

class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    artifact_version_id: Mapped[int] = Column(Integer, ForeignKey("artifact_versions.id"), nullable=False)
    parent_candidate_id: Mapped[int | None] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )
    round_number: Mapped[int] = Column(Integer, nullable=False)

    mutation_strategy: Mapped[str] = Column(String(100), nullable=False)
    is_pareto_optimal: Mapped[bool] = Column(Boolean, default=False, nullable=False)
    status: Mapped[CandidateStatus] = Column(SAEnum(CandidateStatus), default=CandidateStatus.GENERATED, nullable=False)

    composite_score: Mapped[float | None] = Column(Float, nullable=True)
    scores: Mapped[dict | None] = Column(JSON, nullable=True)
    passed_constraints: Mapped[bool] = Column(Boolean, default=True, nullable=False)
    regression_passed: Mapped[bool | None] = Column(Boolean, nullable=True)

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
    recommended_candidate_id: Mapped[int | None] = Column(
        Integer, ForeignKey("candidates.id"), nullable=True
    )

    summary: Mapped[str | None] = Column(Text, nullable=True)
    metric_trends: Mapped[dict | None] = Column(JSON, nullable=True)
    candidate_comparison: Mapped[dict | None] = Column(JSON, nullable=True)
    resource_consumption: Mapped[dict | None] = Column(JSON, nullable=True)
    stop_reason_detail: Mapped[str | None] = Column(Text, nullable=True)

    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)

    run: Mapped[Run] = relationship("Run", back_populates="reports")
    recommended_candidate: Mapped[Candidate | None] = relationship("Candidate")


# ── RunLog ─────────────────────────────────────────────────────────────────────

class RunLog(Base):
    """A single log entry emitted during an optimization run (for the UI console)."""
    __tablename__ = "run_logs"

    id: Mapped[int] = Column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = Column(Integer, ForeignKey("runs.id"), nullable=False)
    phase: Mapped[str | None] = Column(String(50), nullable=True)
    message: Mapped[str] = Column(Text, nullable=False)
    created_at: Mapped[datetime] = Column(DateTime, default=datetime.now, nullable=False)


# Offline evaluation plans are separate from optimizer checkpoints.
class EvaluationPlan(Base):
    __tablename__ = "evaluation_plans"

    id = Column(String(36), primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)
    run_id = Column(Integer, ForeignKey("runs.id"), unique=True)
    state = Column(String(20), nullable=False, index=True, default="preview")
    snapshot = Column(JSON, nullable=False)
    seal = Column(String(64), nullable=False)
    evidence = Column(JSON)
    evidence_sha = Column(String(64))
    result_sha = Column(String(64))
    lease_token = Column(String(36))
    lease_until = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=datetime.now)


class EvaluationVariant(Base):
    __tablename__ = "evaluation_variants"

    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)
    variant = Column(String(8), primary_key=True)
    settings = Column(JSON, nullable=False)


class EvaluationTrial(Base):
    __tablename__ = "evaluation_trials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["plan_id", "variant"], ["evaluation_variants.plan_id", "evaluation_variants.variant"]
        ),
    )

    plan_id = Column(String(36), primary_key=True)
    variant = Column(String(8), primary_key=True)
    business = Column(String(120), primary_key=True)
    partition = Column(String(32), primary_key=True)
    case_id = Column(String(180), primary_key=True)
    repeat = Column(Integer, primary_key=True)
    test_case_id = Column(Integer, ForeignKey("test_cases.id"), nullable=False)
    contract = Column(String(64), nullable=False)
    detail = Column(JSON)


class WorkbookDelivery(Base):
    """The published XLSX bytes, never an arbitrary path in a worker's filesystem."""
    __tablename__ = "workbook_deliveries"
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)
    trial_id = Column(String(64), primary_key=True)
    content = Column(LargeBinary(length=16777215), nullable=False)


class EvaluationCharge(Base):
    """One durable reservation before each outbound call, including interrupted calls."""
    __tablename__ = "evaluation_charges"
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)
    branch = Column(String(16), primary_key=True)
    number = Column(Integer, primary_key=True)
    reserved = Column(Integer, nullable=False)
    settled = Column(JSON, nullable=True)


class _Decision:
    """Append-only decisions are separate from the evidence and optimizer output."""

    revision = Column(Integer, primary_key=True)
    binding = Column(String(64), nullable=False)
    reviewer = Column(String(128), nullable=False)
    decision = Column(String(12), nullable=False)
    reason = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)


class EvaluationDecision(_Decision, Base):
    __tablename__ = "evaluation_decisions"

    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)


class IterationDecision(_Decision, Base):
    __tablename__ = "iteration_decisions"

    run_id = Column(Integer, ForeignKey("runs.id"), primary_key=True)
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), nullable=False)
    evidence = Column(JSON, nullable=False)


# V4 identities live in new tables. Existing projects initially have no memberships.
class SiteUser(Base):
    __tablename__ = "site_users"
    id = Column(Integer, primary_key=True)
    username = Column(String(64), nullable=False, unique=True)
    password_hash = Column(String(192), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True)
    admin = Column(Boolean, nullable=False, default=False)
    can_create = Column(Boolean, nullable=False, default=False)
    failures = Column(Integer, nullable=False, default=0)
    retry_after = Column(DateTime)


class SiteSession(Base):
    __tablename__ = "site_sessions"
    digest = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("site_users.id"), index=True, nullable=False)
    expires = Column(DateTime, nullable=False)


class ProjectMember(Base):
    __tablename__ = "project_members"
    project_id = Column(Integer, ForeignKey("projects.id"), primary_key=True)
    user_id = Column(Integer, ForeignKey("site_users.id"), primary_key=True)
    role = Column(String(16), nullable=False)


class AccessChange(Base):
    __tablename__ = "access_changes"
    id = Column(Integer, primary_key=True)
    actor_id = Column(Integer, ForeignKey("site_users.id"), nullable=False)
    target_id = Column(Integer, ForeignKey("site_users.id"), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id"))
    change = Column(String(160), nullable=False)
    at = Column(DateTime, nullable=False, default=datetime.now)


class EvaluationRequester(Base):
    __tablename__ = "evaluation_requesters"
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)
    user_id = Column(Integer, ForeignKey("site_users.id"), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False)


class RegressionSchedule(Base):
    """All schedule timestamps are naive UTC, second precision (also on MySQL)."""

    __tablename__ = "regression_schedules"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id"), nullable=False, index=True)
    owner_id = Column(Integer, ForeignKey("site_users.id"), nullable=False)
    source_id = Column(String(36), ForeignKey("evaluation_plans.id"), nullable=False)
    # A stopped schedule keeps its audit trail but releases the baseline.
    reserved_source = Column(String(36), unique=True)
    baseline_sha = Column(String(64), nullable=False)
    interval_minutes = Column(Integer, nullable=False)
    next_at = Column(DateTime, nullable=False, index=True)
    state = Column(String(16), nullable=False, default="active")
    reason = Column(String(48))
    revision = Column(Integer, nullable=False, default=1)
    skipped = Column(Integer, nullable=False, default=0)


class RegressionOccurrence(Base):
    __tablename__ = "regression_occurrences"
    schedule_id = Column(Integer, ForeignKey("regression_schedules.id"), primary_key=True)
    scheduled_at = Column(DateTime, primary_key=True)
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), nullable=False, unique=True)
    queued_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime)


class PersonalModel(Base):
    """One immutable endpoint/model/owner binding. Temporary records serve one job."""
    __tablename__ = "personal_models"
    id = Column(String(36), primary_key=True)
    user_id = Column(Integer, ForeignKey("site_users.id"), nullable=False, index=True)
    config = Column(JSON, nullable=False)
    encrypted = Column(Text, nullable=False)
    expires = Column(DateTime, index=True)
    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), unique=True)


class IterationGrant(Base):
    """A one-use claim on the existing encrypted record. No second copy of the key."""
    __tablename__ = "iteration_grants"
    model_id = Column(
        String(36), ForeignKey("personal_models.id", ondelete="CASCADE"), primary_key=True
    )
    source_run_id = Column(Integer, ForeignKey("runs.id"), nullable=False, index=True)
    run_id = Column(Integer, ForeignKey("runs.id", ondelete="CASCADE"), unique=True)


class TrialAssessment(Base):
    """Independent reviewer verdict. Does not mutate a frozen trial or report."""
    __tablename__ = "trial_assessments"

    plan_id = Column(String(36), ForeignKey("evaluation_plans.id"), primary_key=True)
    subject_sha = Column(String(64), primary_key=True)
    reviewer_id = Column(Integer, ForeignKey("site_users.id"), primary_key=True)
    rubric_sha = Column(String(64), primary_key=True)
    assessment = Column(JSON, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
