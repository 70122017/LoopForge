"""The website compares saved runs without executing a model or disclosing locked answers."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes import evaluations, runs
from apps.api.app.core.database import Base, get_db
from apps.api.app.models import (
    Candidate,
    Execution,
    MetricDefinition,
    MetricDirection,
    MetricResult,
    Run,
)
from apps.api.app.models import TestCase as CaseRecord
from packages.evaluation.splits import FrozenDatasetSplit, compute_dataset_hash, create_frozen_split

URL = "/api/runs/1/candidates/9/review"


@pytest.fixture
def project():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    app = FastAPI()
    app.include_router(evaluations.router)
    app.include_router(runs.router)
    with Session(engine) as db:
        app.dependency_overrides[get_db] = lambda: db
        db.add_all(
            [
                Run(id=1, task_id=1, run_label="a", start_artifact_version_id=1),
                Run(id=2, task_id=1, run_label="b", start_artifact_version_id=1),
                Candidate(
                    id=9, run_id=1, artifact_version_id=2, round_number=1, mutation_strategy="local"
                ),
                CaseRecord(id=1, dataset_id=1, question="a", expected_answer="1"),
                CaseRecord(id=2, dataset_id=1, question="b", expected_answer="2"),
                CaseRecord(
                    id=3, dataset_id=1, question="locked-input", expected_answer="locked-key"
                ),
            ]
        )
        for i, (run, item, version, answer) in enumerate(
            [(1, 1, 1, "0"), (1, 1, 2, "1"), (1, 2, 1, "2"), (2, 2, 2, "2")], 1
        ):
            db.add(
                Execution(
                    id=i, run_id=run, test_case_id=item, artifact_version_id=version, answer=answer
                )
            )
        db.commit()
        yield TestClient(app), db
    engine.dispose()


def test_history_is_scoped_and_never_invents_a_holdout(project):
    client, db = project
    recent = client.get("/api/runs").json()
    assert [x["has_candidates"] for x in recent] == [False, True]
    assert not recent[1]["has_report"]
    assert client.get("/api/runs/2/candidates/9/review").status_code == 404
    result = client.get(URL).json()
    assert set(result["splits"]) == {"all", "history"}
    assert "没有独立验收题" in result["note"]
    stats = result["splits"]["all"]
    assert (stats["fixed"], stats["paired"], stats["missing"]) == (1, 1, 1)
    assert result["rows"][1]["candidate"]["reason"] == "missing"
    db.add(Execution(run_id=1, test_case_id=1, artifact_version_id=2, answer="1"))
    db.commit()
    assert client.get(URL).status_code == 409


def test_report_uses_same_family_root_as_automatic_partitioning(project):
    client, db = project
    db.get(CaseRecord, 2).parent_case_id = 1
    db.get(CaseRecord, 3).parent_case_id = 2
    db.add_all(
        CaseRecord(id=i, dataset_id=1, question=f"other {i}", expected_answer="1")
        for i in range(4, 7)
    )
    split = create_frozen_split(db.query(CaseRecord).all())
    db.get(Run, 1).run_config = {"dataset_split": split.to_dict()}
    db.commit()
    report = client.get(URL).json()
    assert report["splits"]["all"]["cases"] == 6
    assert report["splits"]["all"]["families"] == 4


def test_saved_scores_take_priority_and_missing_scores_are_not_guessed(project):
    client, db = project
    db.add_all(
        [
            MetricDefinition(
                id=1, run_id=1, name="accuracy", direction=MetricDirection.HIGHER_BETTER
            ),
            MetricResult(execution_id=1, metric_definition_id=1, score=0.9),
            MetricResult(execution_id=2, metric_definition_id=1, score=0.6),
        ]
    )
    db.get(Run, 1).run_config = {"reflection_quality_threshold": 0.8}
    db.commit()
    result = client.get(URL).json()
    assert result["splits"]["all"]["regressed"] == 1
    assert result["rows"][1]["baseline"]["reason"] == "missing_score"


def test_frozen_plan_includes_unseen_cases_but_keeps_locked_answers_private(project):
    client, db = project
    split = FrozenDatasetSplit(
        (1,), (2,), (3,), 0, compute_dataset_hash(db.query(CaseRecord).all())
    )
    db.get(Run, 1).run_config = {"dataset_split": split.to_dict(), "secret": "never-expose"}
    db.commit()
    result = client.get(URL)
    assert result.json()["splits"]["holdout"]["missing"] == 1
    assert "locked-" not in result.text and "never-expose" not in result.text
    for version, answer in [(1, "locked-wrong"), (2, "locked-key")]:
        db.add(Execution(run_id=1, artifact_version_id=version, test_case_id=3, answer=answer))
    db.commit()
    result = client.get(URL)
    assert result.json()["splits"]["holdout"]["fixed"] == 1
    assert "locked-" not in result.text
    db.get(CaseRecord, 3).question = "changed"
    db.commit()
    assert client.get(URL).status_code == 409


def test_json_rescore_is_temporary_and_never_changes_persisted_history(project):
    client, db = project
    db.get(CaseRecord, 1).expected_answer = '{"a":1,"b":2}'
    db.get(Execution, 1).answer = '{"b":2,"a":1}'
    db.get(Execution, 2).answer = '{"a":1,"b":2}'
    db.commit()
    before = client.get(URL).json()
    assert before["splits"]["all"]["fixed"] == 1
    assert client.get(URL + "?rescore_json=true").json()["splits"]["all"]["kept"] == 1
    assert client.get(URL).json() == before
    db.get(CaseRecord, 2).expected_answer = "not json"
    db.commit()
    assert client.get(URL + "?rescore_json=true").status_code == 422
