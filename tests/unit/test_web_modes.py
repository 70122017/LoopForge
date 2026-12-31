"""The same API and runner as the website, isolated from local data and providers."""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes import evaluations, optimization, runs
from apps.api.app.core.database import Base, get_db
from apps.api.app.models import Candidate, Execution, Reflection, Run
from packages.adapters.protocol import AdapterResponse, UsageData
from packages.evaluation.graders import Grader
from packages.loop_core.runner import LoopRunner


@pytest.mark.parametrize(
    "kind,expected,answer,passed",
    [
        ("json", '{"a": 1, "b": ["x",true]}', '{"b":["x",true],"a":1.0}', True),
        ("json", '{"a":1}', '{"a":true}', False),
        ("json", '{"a":1}', '{"a":0,"a":1}', False),
        ("json", "[1,2]", "[2,1]", False),
        ("json", "null", "NaN", False),
        ("exact", "yes", " yes", False),
        ("numeric", "1", "1.00", True),
        ("numeric", "1", "1%", False),
        ("numeric", "10000000000000001", "10000000000000000", False),
        ("rules", '{"contains":["成交"],"excludes":["估算"],"max_length":5}', "已成交", True),
        ("rules", '{"contains":["成交"],"excludes":["估算"]}', "估算成交", False),
        ("rules", '{"required_keys":["x"]}', '{"a":0}', False),
        (
            "tool",
            '[{"tool":"search","params":{"n":1}}]',
            '[{"params":{"n":1},"tool":"search"}]',
            True,
        ),
        (
            "tool",
            '[{"tool":"search","params":{"n":1}}]',
            '[{"tool":"search","params":{"n":true}}]',
            False,
        ),
    ],
)
def test_grader(kind, expected, answer, passed):
    score, reason = Grader(kind=kind).grade(answer, expected)
    assert bool(score) is passed
    assert (reason == "ok") is passed


def test_tolerance_boundaries_and_invalid_references():
    g = Grader(kind="numeric", abs_tol=0.01, rel_tol=0.001)
    assert g.grade("0.01", "0")[0] == g.grade("1001", "1000")[0] == 1
    assert g.grade("1001.01", "1000")[0] == 0
    for bad in ("NaN", "1e999999", "+Inf", "one"):
        with pytest.raises(ValueError):
            g.reference(bad)
    with pytest.raises(ValidationError):
        Grader(kind="exact", abs_tol=1)
    for text in ("{}", '{"max_length":0}', '{"contains":[]}', '{"typo":true}'):
        with pytest.raises(ValueError):
            Grader(kind="rules").reference(text)


@pytest.fixture
def api(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    app = FastAPI()
    for route in (optimization, runs, evaluations):
        app.include_router(route.router)

    def db():
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = db
    monkeypatch.setattr(optimization, "SessionLocal", factory)
    monkeypatch.setattr(optimization, "_run_in_background", lambda run_id: None)
    with TestClient(app) as client:
        yield client, factory
    engine.dispose()


def plan(mode="compare"):
    return {
        "run_mode": mode,
        "grader": {"kind": "json"},
        "adapter_type": "replay",
        "prompt_content": "v1",
        "candidate_content": "v2" if mode == "compare" else None,
        "test_cases": [
            {
                "question": str(i),
                "expected_answer": '{"a":1,"b":2}',
                "baseline_answer": "{}" if i % 2 else '{"b":2, "a":1}',
                "candidate_answer": '{"a":1,"b":2}',
            }
            for i in range(8)
        ],
    }


def forbidden(*args, **kwargs):
    pytest.fail("a replay or local score attempted to create a model")


@pytest.mark.parametrize("mode", ["evaluate", "compare"])
@pytest.mark.parametrize("artifact", ["prompt", "skill"])
def test_offline_web_versions(api, mode, artifact):
    client, factory = api
    body = {**plan(mode), "artifact_type": artifact}
    run_id = client.post("/api/optimization/run", json=body).json()["run_id"]
    runner = LoopRunner(factory, adapter_factory=forbidden, llm_client_factory=forbidden)
    result = asyncio.run(runner.execute(run_id))
    url = f"/api/runs/{run_id}"
    assert result["rounds"] == 0 and result["versions"][0]["passed"] == 4
    assert client.get(url).json()["phase"] == "completed"
    report = client.get(url + "/report").json()
    assert json.loads(report["summary"])["evaluation_mode"] == "fixed"
    assert report["recommended_candidate_id"] is None
    assert report["resource_consumption"]["total_tokens"] == 0
    rows = client.get(url + "/baseline-review").json()["rows"]
    assert len(rows) == 8 and all(row["split"] == "fixed" for row in rows)
    assert rows[1]["baseline"]["reason"] == "json_mismatch"
    with factory() as db:
        assert db.query(Reflection).count() == 0
        assert db.query(Execution).count() == (8 if mode == "evaluate" else 16)
        assert db.query(Candidate).count() == int(mode == "compare")
    if mode == "compare":
        candidate = client.get(url + "/candidates").json()[0]
        assert candidate["execution_count"] == 8
        endpoint = url + f"/candidates/{candidate['id']}/review"
        review = client.get(endpoint).json()
        assert review["splits"]["fixed"]["fixed"] == 4
        assert client.get(endpoint + "?rescore_json=true").status_code == 409


def test_invalid_plan_never_creates_a_run(api):
    client, factory = api
    for update in (
        {"candidate_content": "v1"},
        {"candidate_content": None},
        {"grader": {"kind": "judge"}},
        {"run_mode": "optimize", "candidate_content": None},
        {"test_cases": plan()["test_cases"] * 7},
        {"test_cases": [{"question": "x", "expected_answer": "{bad}"}]},
    ):
        assert "error" in client.post("/api/optimization/run", json={**plan(), **update}).json()
    with factory() as db:
        assert db.query(Run).count() == 0


def test_two_frozen_instruction_skills_only_receive_inputs(api):
    client, factory = api
    body = {
        "run_mode": "compare",
        "grader": {"kind": "numeric", "abs_tol": 0.1},
        "artifact_type": "skill",
        "adapter_type": "llm_classifier",
        "prompt_content": "skill A",
        "candidate_content": "skill B",
        "test_cases": [{"question": "price?", "expected_answer": "12"}],
    }
    run_id = client.post("/api/optimization/run", json=body).json()["run_id"]
    calls = []

    class Adapter:
        @property
        def capabilities(self):
            return {"usage": True}

        async def execute(self, request):
            assert request.input == {"question": "price?"}
            calls.append(request.artifact_content)
            return AdapterResponse(
                answer="11" if len(calls) == 1 else "12.1", usage=UsageData(3, 2)
            )

    run = LoopRunner(factory, adapter_factory=lambda *args: Adapter(), llm_client_factory=forbidden)
    result = asyncio.run(run.execute(run_id))
    assert calls == ["skill A", "skill B"]
    assert [row["passed"] for row in result["versions"]] == [0, 1]
    assert client.get(f"/api/runs/{run_id}").json()["tokens_consumed"] == 10


def test_web_sample_has_equal_totals_but_both_a_fix_and_a_regression(api):
    from pathlib import Path

    client, factory = api
    sample = Path(__file__).resolve().parents[2] / "examples/benchmark/web_compare.json"
    body = {**plan(), "test_cases": json.loads(sample.read_text(encoding="utf-8"))}
    run_id = client.post("/api/optimization/run", json=body).json()["run_id"]
    result = asyncio.run(
        LoopRunner(factory, adapter_factory=forbidden, llm_client_factory=forbidden).execute(run_id)
    )
    assert [v["passed"] for v in result["versions"]] == [2, 2]
    url = f"/api/runs/{run_id}/candidates"
    candidate_id = client.get(url).json()[0]["id"]
    review = client.get(f"{url}/{candidate_id}/review").json()
    stats = review["splits"]["fixed"]
    assert (stats["kept"], stats["fixed"], stats["regressed"], stats["net_pp"]) == (1, 1, 1, 0)


def test_model_judging_uses_one_judge_per_answer_and_never_mutates(api):
    from packages.loop_core.llm_client import LLMResponse, LLMUsage

    client, factory = api
    body = {
        "run_mode": "evaluate",
        "grader": {"kind": "judge"},
        "adapter_type": "llm_classifier",
        "prompt_content": "summarize",
        "test_cases": [{"question": "hello", "expected_answer": "hi"}],
    }
    run_id = client.post("/api/optimization/run", json=body).json()["run_id"]
    calls = []

    class Target:
        @property
        def capabilities(self):
            return {"usage": True}

        async def execute(self, request):
            assert request.input == {"question": "hello"}
            return AdapterResponse(answer="greetings", usage=UsageData(3, 2))

    class Judge:
        async def judge(self, *args):
            calls.append(args)
            return LLMResponse(content="", parsed={"score": 0.75}, usage=LLMUsage(2, 1))

    runner = LoopRunner(
        factory, adapter_factory=lambda *a: Target(), llm_client_factory=lambda *a: Judge()
    )
    result = asyncio.run(runner.execute(run_id))
    assert calls == [("hello", "greetings", "hi")]
    assert result["versions"][0]["mean"] == 0.75
    assert client.get(f"/api/runs/{run_id}").json()["tokens_consumed"] == 8
