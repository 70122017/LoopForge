"""Run the website against a local HTTP substitute and real upstream GEPA."""

import asyncio
import json
import random
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes import datasets, evaluations, optimization, runs
from apps.api.app.core.database import Base, get_db
from apps.api.app.models import Dataset, Execution, Run
from apps.api.app.models import TestCase as Case
from packages.gepa_optimizer.pareto import CandidateScore, ParetoSelector
from packages.loop_core.llm_client import LLMClient
from packages.loop_core.runner import LoopRunner
from packages.loop_core.runtime_secrets import clear_run_secrets
from packages.optimizers import TrainingReview

EXAMPLE = json.loads(
    (Path(__file__).resolve().parents[2] / "examples/benchmark/gepa_offline.json").read_text()
)
SEED = EXAMPLE["prompt_content"]
CHILD = EXAMPLE["mock_rewrite"]
START_BACKGROUND = optimization._run_in_background


def payload(engine="gepa", selection="pareto", **limits):
    return {
        **{k: v for k, v in EXAMPLE.items() if k != "mock_rewrite"},
        "test_cases": [dict(row) for row in EXAMPLE["test_cases"]],
        "run_mode": "optimize",
        "optimizer": {
            "engine": engine,
            **({"selection": selection} if engine == "gepa" else {}),
            "defer_locked": True,
            **limits,
        },
        "llm": {"api_base": "https://offline.invalid", "model_name": "optimizer"},
        "test_llm": {"api_base": "https://offline.invalid", "model_name": "target"},
    }


class Transport:
    def __init__(self):
        self.requests = []
        self.retry_at = None
        self.proposal = CHILD

    def __call__(self, request):
        assert request.url.host == "offline.invalid"
        body = json.loads(request.content)
        self.requests.append(body)
        if len(self.requests) == self.retry_at:
            return httpx.Response(429)
        messages = body["messages"]
        user = messages[-1]["content"]
        if body["model"] == "target":
            value = int(user.split("-")[-1][:-1])
            instruction = messages[0]["content"]
            pad = "Pad to three digits" in instruction and (
                "only below 4" not in instruction or value < 4
            )
            text = f"{value:03}" if pad else str(value)
        elif "Failed Cases:\n" in user:
            failures = json.loads(user.split("Failed Cases:\n")[1].split("\n\nMetrics:")[0])
            text = json.dumps(
                {
                    "diagnoses": [
                        {
                            "test_case_id": item["test_case_id"],
                            "category": "prompt_gap",
                            "cause": "width unspecified",
                            "input_quote": "Record-",
                            "action": "Specify three digits",
                            "risk": "Already long IDs",
                        }
                        for item in failures
                    ]
                }
            )
        elif "Mutation Strategy:" in user:
            text = json.dumps({"changes": [{"find": SEED, "replace": self.proposal}]})
        else:
            proposal = self.proposal.pop(0) if isinstance(self.proposal, list) else self.proposal
            text = "```\n" + proposal + "\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )


@pytest.fixture
def web(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    app = FastAPI()
    for route in (optimization, runs, evaluations, datasets):
        app.include_router(route.router)

    def db():
        with factory() as session:
            yield session

    transport = Transport()

    async def get_client(self):
        if self._client is None:
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        return self._client

    queued = []
    app.dependency_overrides[get_db] = db
    monkeypatch.setattr(optimization, "SessionLocal", factory)
    monkeypatch.setattr(optimization, "_run_in_background", queued.append)
    monkeypatch.setattr(LLMClient, "_get_client", get_client)
    monkeypatch.setattr(
        "packages.loop_core.runner.resolve_model_api_key", lambda *a, **kw: "offline"
    )
    with TestClient(app) as client:

        def execute(body):
            created = client.post("/api/optimization/run", json=body).json()
            assert created.get("run_id") == queued[-1], created
            ident = created["run_id"]
            asyncio.run(LoopRunner(factory).execute(ident))
            report = client.get(f"/api/runs/{ident}/report").json()
            return ident, json.loads(report["summary"]), report

        yield client, factory, transport, execute
    for ident in queued:
        clear_run_secrets(ident)
    engine.dispose()


@pytest.mark.parametrize(
    "engine,selection",
    [
        ("legacy", None),
        ("gepa", "current_best"),
        ("gepa", "pareto"),
    ],
)
def test_three_searches(web, monkeypatch, engine, selection):
    _, factory, transport, execute = web
    selected = []
    if engine == "gepa":
        gepa = pytest.importorskip("gepa")
        original = gepa.optimize

        def spy(**kw):
            selected.append(kw["candidate_selection_strategy"])
            assert kw["frontier_type"] == "instance" and not kw["use_merge"]
            return original(**kw)

        monkeypatch.setattr(gepa, "optimize", spy)
    ident, summary, report = execute(payload(engine, selection))
    assert selected == ([selection] if selection else [])
    assert summary["optimizer_engine"] == engine
    assert summary["recommendation"] == "pending_acceptance"
    assert summary["validation_winner_score"] == 1.0 and summary["baseline_score"] == 0.0
    assert summary["locked_test_passed"] is None and not report["recommended_candidate_id"]
    calls = report["resource_consumption"]["budget"]["calls"]
    assert sum(calls.values()) == len(transport.requests)
    assert report["resource_consumption"]["total_tokens"] == 7 * sum(calls.values())
    assert calls == (
        {"target": 10, "gepa_reflect": 1}
        if selection
        else {"target": 16, "reflect": 1, "mutate": 1}
    )
    diff = report["candidate_comparison"]["candidates"][0]["diff"]
    assert f"-{SEED}\n+{CHILD}" in diff
    with factory() as db:
        split = db.get(Run, ident).run_config["dataset_split"]
        locked, val = split["locked_test_ids"], split["validation_ids"]
        assert db.query(Execution).filter(Execution.test_case_id.in_(locked)).count() == 0
        optimizer_inputs = str([r for r in transport.requests if r["model"] == "optimizer"])
        for case_id in locked + val:
            assert db.get(Case, case_id).question not in optimizer_inputs
        assert "Record-" in optimizer_inputs
    if selection:
        trace = report["candidate_comparison"]["search"]
        assert trace["metric_calls"] == 10
        assert trace["attempts"][0]["pool_index"] == 1


def test_missing_package_and_invalid_settings_never_start(web, monkeypatch):
    client, factory, transport, _ = web
    from importlib.metadata import PackageNotFoundError

    def missing(_):
        raise PackageNotFoundError("gepa")

    monkeypatch.setattr("packages.optimizers.metadata.version", missing)
    url = "/api/optimization/run"
    assert "gepa==0.1.4" in client.post(url, json=payload()).json()["error"]
    monkeypatch.setattr("packages.optimizers.metadata.version", lambda _: "0.0.1")
    assert "0.0.1" in client.post(url, json=payload()).json()["error"]
    for changes in (
        {"artifact_type": "skill"},
        {"run_mode": "evaluate"},
        {"grader": {"kind": "judge"}},
        {"test_cases": payload()["test_cases"][:3]},
    ):
        assert "error" in client.post(url, json={**payload(), **changes}).json()
    assert client.post(url, json=payload(selection="typo")).status_code == 422
    with factory() as db:
        assert not db.query(Run).count() and not transport.requests


@pytest.mark.parametrize("complementary", [True, False])
def test_official_front_retains_unique_strengths(complementary):
    pytest.importorskip("gepa")
    from gepa.gepa_utils import select_program_candidate_from_pareto_front

    rows = [[1, 1, 1, 1, 0], [1, 1, 0, 0, 1] if complementary else [1, 1, 1, 0, 0]]
    scores = [sum(row) / len(row) for row in rows]
    front = {j: {i for i, x in enumerate(col) if x == max(col)} for j, col in enumerate(zip(*rows))}
    selected = {
        select_program_candidate_from_pareto_front(front, scores, random.Random(i))
        for i in range(24)
    }
    assert selected == ({0, 1} if complementary else {0})
    local = ParetoSelector().select_pareto_front(
        [CandidateScore(i, {"accuracy": s}) for i, s in enumerate(scores)],
        {"accuracy": "higher_better"},
    )
    assert [c.candidate_id for c in local] == [0]


def test_acceptance_waits_for_entire_frozen_cohort(web):
    pytest.importorskip("gepa")
    from packages.optimizers.acceptance import accept_frozen_group

    client, factory, transport, execute = web
    ids = [execute(payload("legacy"))[0], execute(payload(selection="current_best"))[0]]
    before = len(transport.requests)
    runner = LoopRunner(factory)
    with pytest.raises(ValueError, match="三个不同"):
        asyncio.run(accept_frozen_group(runner, ids))
    assert len(transport.requests) == before
    ids.append(execute(payload())[0])
    before = len(transport.requests)
    asyncio.run(accept_frozen_group(runner, ids))
    assert len(transport.requests) == before + 12
    for ident in ids:
        report = client.get(f"/api/runs/{ident}/report").json()
        summary = json.loads(report["summary"])
        assert summary["locked_test_passed"] and report["recommended_candidate_id"]
        assert summary["locked_partition_role"] == "group_acceptance"
    with pytest.raises(ValueError, match="不可重复"):
        asyncio.run(accept_frozen_group(runner, ids))
    assert len(transport.requests) == before + 12


def test_mismatched_search_groups_stay_sealed(web):
    pytest.importorskip("gepa")
    from packages.optimizers.acceptance import accept_frozen_group

    _, factory, transport, execute = web
    ids = [
        execute(payload("legacy"))[0],
        execute(payload(selection="current_best"))[0],
        execute({**payload(), "split_seed": 46})[0],
    ]
    before = len(transport.requests)
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(accept_frozen_group(LoopRunner(factory), ids))
    assert len(transport.requests) == before


def cohort_payload(arm, sizes=(24, 12, 60)):
    from packages.benchmark.finqa_g02 import search_settings

    partitions = [
        name
        for name, n in zip(("train", "validation", "locked_test"), sizes, strict=True)
        for _ in range(n)
    ]
    return {
        **payload(),
        **search_settings(arm),
        "test_cases": [
            {
                "question": f"Record-{i}!",
                "expected_answer": f"{i:03}" if i != 96 else "96",
                "partition": part,
                "family_id": f"firm-{(i - 1) // 2}",
            }
            for i, part in enumerate(partitions, 1)
        ],
    }


def reviewed(body, positions, version="test-v1"):
    train = [
        (row["question"], row["expected_answer"])
        for row in body["test_cases"]
        if row.get("partition") == "train"
    ]
    body["optimizer"]["training_review"] = {
        "version": version,
        "excluded_positions": positions,
        "fingerprint": TrainingReview.signature(version, positions, train),
    }
    return body


@pytest.mark.parametrize("arm", "BCD")
def test_search_excludes_reviewed_cases_before_sampling_or_reflection(web, arm):
    if arm != "B":
        pytest.importorskip("gepa")
    client, factory, transport, execute = web
    omitted = [4, 5, 16, 18, 19, 23]
    body = cohort_payload(arm)
    for i in omitted:
        body["test_cases"][i - 1]["expected_answer"] = f"excluded-label-{i}"
    ident, summary, report = execute(reviewed(body, omitted))
    assert summary["train_case_count"] == 24 and summary["eligible_train_case_count"] == 18
    assert summary["training_review"] == body["optimizer"]["training_review"]
    assert summary["recommendation"] == "pending_acceptance"
    requests = str(transport.requests)
    assert "excluded-label-" not in requests
    assert all(f"Record-{i}!" not in requests for i in omitted + list(range(37, 97)))
    feedback = str([r for r in transport.requests if r["model"] == "optimizer"])
    assert "Record-" in feedback and all(f"Record-{i}!" not in feedback for i in range(25, 37))
    assert all(f"Record-{i}!" in requests for i in range(25, 37))
    with factory() as db:
        run = db.get(Run, ident)
        train = run.run_config["dataset_split"]["train_ids"]
        assert len(train) == 24
        excluded_ids = {train[i - 1] for i in omitted}
        assert not db.query(Execution).filter(Execution.test_case_id.in_(excluded_ids)).count()
        if arm != "B":
            for attempt in report["candidate_comparison"]["search"]["attempts"]:
                assert not excluded_ids.intersection(attempt["training_ids"])
    review = client.get(f"/api/runs/{ident}/baseline-review").json()
    assert "6 题隔离" in review["note"]
    assert sum(r["split"] == "dev" for r in review["rows"]) == (18 if arm == "B" else 0)


def test_training_review_rejected_before_job_or_request(web):
    client, factory, transport, _ = web
    url = "/api/optimization/run"
    for positions in ([0], [25], [3, 3], [3, 2], list(range(1, 25))):
        assert "error" in client.post(url, json=reviewed(cohort_payload("B"), positions)).json()
    for field in ("question", "expected_answer"):
        body = reviewed(cohort_payload("B"), [3])
        body["test_cases"][2][field] = "changed"
        assert "复核" in client.post(url, json=body).json()["error"]
    body = reviewed(cohort_payload("B"), [3])
    body["optimizer"]["training_review"]["excluded_positions"] = [4]
    assert "复核" in client.post(url, json=body).json()["error"]
    with factory() as db:
        assert not db.query(Run).count() and not transport.requests


@pytest.mark.parametrize("arm", "BCD")
def test_g02_replay_learning_signal_without_new_answers(web, monkeypatch, arm):
    """Replay A's numbers under opaque IDs. All proposals are no-ops, validation is synthetic."""
    from packages.benchmark import finqa_g02 as exp
    from packages.benchmark.materials import load

    if arm != "B":
        pytest.importorskip("gepa")
    _, _, transport, execute = web
    rows = load(exp.DEV_AUDIT)["results"]
    excluded = load(exp.REVIEW)["excluded_from_search"]
    omitted = [row["index"] for row in rows if row["id"] in excluded]
    body = cohort_payload(arm)
    body.update(grader=exp.GRADER, prompt_content=exp.pilot.RULE, optimization_goal=exp.GOAL)
    for case, row in zip(body["test_cases"][:24], rows, strict=True):
        case["expected_answer"] = str(row["expected"])
    for case in body["test_cases"][24:]:
        case["expected_answer"] = "-1"

    def replay(self, request):
        assert request.url.host == "offline.invalid"
        req = json.loads(request.content)
        self.requests.append(req)
        if req["model"] == "target":
            i = int(req["messages"][-1]["content"].removeprefix("Record-")[:-1])
            assert i not in omitted and 1 <= i <= 36
            text = json.dumps({"answer": rows[i - 1]["answer"] if i <= 24 else 0})
        elif arm == "B":
            text = '{"diagnoses":[]}'
        else:
            text = "```\n" + exp.pilot.RULE + "\n```"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    monkeypatch.setattr(Transport, "__call__", replay)
    _, summary, report = execute(reviewed(body, omitted))
    assert not summary["validation_winner_id"]
    feedback = [str(r["messages"]) for r in transport.requests if r["model"] == "optimizer"]
    assert all(f"Record-{i}!" not in str(feedback) for i in omitted + list(range(25, 97)))
    batches = [[i for i in (10, 12, 17) if f"Record-{i}!" in text] for text in feedback]
    assert all(batches) and {i for batch in batches for i in batch} == {10, 12, 17}
    if arm == "B":
        assert batches == [[10, 12, 17]]
    else:
        trace = report["candidate_comparison"]["search"]
        assert len(trace["attempts"]) == 10
        # No-op proposals remove the choice of parent. The two selectors must now
        # see the same complete schedule, including the five all-correct batches.
        rng = random.Random(exp.search_settings(arm)["optimizer_seed"])
        schedule = []
        for _ in range(2):
            epoch = [i for i in range(1, 25) if i not in omitted]
            rng.shuffle(epoch)
            schedule.extend(epoch[i : i + 3] for i in range(0, len(epoch), 3))
        assert [s["training_positions"] for s in trace["attempts"]] == schedule[:10]
        assert trace["non_greedy_parent_rounds"] == 0
        assert batches == [[10], [17], [12], [12], [10]]
    print(arm, "development errors reaching reflection:", batches)


def test_different_review_versions_cannot_share_acceptance(web):
    pytest.importorskip("gepa")
    from packages.optimizers.acceptance import accept_frozen_group

    _, factory, transport, execute = web
    ids = []
    for arm in "BCD":
        body = cohort_payload(arm, (6, 2, 2))
        body["max_rounds"] = 1
        ids.append(execute(reviewed(body, [2], "v2" if arm == "D" else "v1"))[0])
    before = len(transport.requests)
    with pytest.raises(ValueError, match="不一致"):
        asyncio.run(accept_frozen_group(LoopRunner(factory), ids))
    assert len(transport.requests) == before


def test_g02_complete_cohort_shared_baseline_and_regression(web):
    pytest.importorskip("gepa")
    from packages.optimizers.acceptance import accept_frozen_group

    client, factory, transport, execute = web
    ids = []
    for arm in "DCB":
        ident, summary, report = execute(cohort_payload(arm))
        ids.append(ident)
        assert summary["recommendation"] == "pending_acceptance"
        assert summary["validation_winner_id"]
        config = client.get(f"/api/runs/{ident}/config").json()
        assert len(config["test_cases"]) == 36 and config["hidden_locked_cases"] == 60
        with factory() as db:
            split = db.get(Run, ident).run_config["dataset_split"]
            assert split["strategy"] == "explicit_family_v1"
            assert [len(split[k]) for k in ("train_ids", "validation_ids", "locked_test_ids")] == [
                24,
                12,
                60,
            ]
    assert all(f"Record-{i}!" not in str(transport.requests) for i in range(37, 97))
    feedback = str([r for r in transport.requests if r["model"] == "optimizer"])
    assert all(f"Record-{i}!" not in feedback for i in range(25, 37))
    before = len(transport.requests)
    result = asyncio.run(accept_frozen_group(LoopRunner(factory), ids))
    assert sum(sum(b["calls"].values()) for b in result["search_budgets"].values()) == before
    for counts in result["search_budgets"].values():
        assert counts["calls"]["target"] <= 180
        assert sum(counts["calls"].values()) - counts["calls"]["target"] <= 10
    assert result["acceptance_budget"]["calls"] == {"target": 240}
    held = transport.requests[before:]
    assert len(held) == 240 and all(r["model"] == "target" for r in held)
    assert sum(r["messages"][0]["content"] == SEED for r in held) == 60
    assert result["baseline_source_run_id"] == ids[-1]
    assert result["accuracy"]["A"] == 1 / 60
    assert result["pairs"]["D-C"]["net_pp"] == 0
    assert result["pairs"]["D-C"]["families"] == 30
    for arm, ident in zip("DCB", ids, strict=True):
        pair = result["pairs"][arm + "-A"]
        assert (pair["fixed"], pair["regressed"], pair["missing"]) == (59, 1, 0)
        report = client.get(f"/api/runs/{ident}/report").json()
        assert not report["recommended_candidate_id"]  # Improved mean but lost a correct case.
        assert report["resource_consumption"]["cohort"] == result
        assert "Record-96!" not in str(report)
    with pytest.raises(ValueError, match="不可重复"):
        asyncio.run(accept_frozen_group(LoopRunner(factory), ids))
    assert len(transport.requests) == before + 240


def test_g02_bad_partitions_never_launch(web):
    client, factory, transport, _ = web
    for change in (
        {"partition": None},
        {"family_id": "  FIRM-12 "},
        {"family_id": None},
        {"question": " reCORD-31! "},
    ):
        body = cohort_payload("B")
        body["test_cases"][0].update(change)
        assert "error" in client.post("/api/optimization/run", json=body).json()
    body = cohort_payload("B")
    body["optimizer"]["acceptance_budget"]["max_target_calls"] = 239
    assert "验收预算" in client.post("/api/optimization/run", json=body).json()["error"]
    with factory() as db:
        assert db.query(Run).count() == 0 and not transport.requests


def test_g02_cannot_reshuffle_or_derive(web):
    client, factory, transport, _ = web
    body = cohort_payload("B")
    task = client.post("/api/optimization/run", json=body).json()["task_id"]
    with factory() as db:
        dataset = db.query(Dataset).filter_by(task_id=task).one().id
    assert client.post(f"/api/runs/{task}/runs", json={"run_label": "new"}).status_code == 409
    assert client.post(f"/api/datasets/{dataset}/derive").status_code == 409
    assert "error" in client.post("/api/optimization/generate-cases", json=body).json()
    assert not transport.requests


def test_g02_web_target_matches_development_request(web, monkeypatch):
    from packages.benchmark import finqa_g02 as exp

    _, _, transport, execute = web
    rows = [
        {
            "id": f"firm{i}/year/page_1",
            "qa": {"question": f"Input {i}", "answer": "private"},
            "table": [],
            "pre_text": [],
            "post_text": [],
        }
        for i in range(10)
    ]
    monkeypatch.setattr(
        exp,
        "verified_selection",
        lambda: {
            "train": rows[:6],
            "validation": rows[6:8],
            "locked_test": rows[8:],
        },
    )
    monkeypatch.setattr(exp, "reference", lambda r: 1.0)

    def send(self, req):
        assert req.url.host == "offline.invalid"
        self.requests.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"answer":1.0009}'}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5},
            },
        )

    monkeypatch.setattr(Transport, "__call__", send)
    # The mock has its own review. The production G02 manifest must reject these IDs.
    with pytest.raises(ValueError, match="development cases"):
        exp.search_payload("B")
    monkeypatch.setattr(
        exp,
        "training_review",
        lambda train: TrainingReview(
            version="fixture",
            excluded_positions=[2],
            fingerprint=TrainingReview.signature(
                "fixture",
                [2],
                [(exp.pilot.body(row)["messages"][1]["content"], "1.0") for row in train],
            ),
        ),
    )
    body = exp.search_payload("B")
    for model in ("llm", "test_llm"):
        body[model]["api_base"] = "https://offline.invalid"
    _, summary, _ = execute(body)
    assert summary["baseline_score"] == 1
    assert transport.requests == [exp.pilot.body(row) for row in rows[:8] if row != rows[1]]
    assert "private" not in str(transport.requests)


@pytest.mark.parametrize("mode", ["no_winner", "retry", "changed", "different_batch", "lost_batch"])
def test_g02_no_extra_calls_or_partial_release(web, monkeypatch, mode):
    pytest.importorskip("gepa")
    from packages.loop_core.budget import ResourceBudgetExhausted
    from packages.optimizers.acceptance import accept_frozen_group

    async def no_sleep(_):
        pass

    monkeypatch.setattr("packages.loop_core.llm_client.asyncio.sleep", no_sleep)
    client, factory, transport, execute = web
    ids = []
    for arm in "BCD":
        body = cohort_payload(arm, sizes=(6, 2, 2))
        body["max_rounds"] = 1
        body["optimizer"]["acceptance_budget"]["max_target_calls"] = 8
        if arm == "D" and mode == "no_winner":
            transport.proposal = "Return an integer."
        ids.append(execute(body)[0])
    before = len(transport.requests)
    runner = LoopRunner(factory)
    if mode in {"different_batch", "lost_batch"}:
        from apps.api.app.models import Report

        with factory() as db:
            report = db.query(Report).filter_by(run_id=ids[-1]).one()
            comparison = json.loads(json.dumps(report.candidate_comparison))
            if mode == "lost_batch":
                comparison["search"]["attempts"].clear()
            else:
                for key in ("training_ids", "training_positions"):
                    comparison["search"]["attempts"][0][key].reverse()
            report.candidate_comparison = comparison
            db.commit()
        with pytest.raises(ValueError, match="批次不一致|抽题记录不完整"):
            asyncio.run(accept_frozen_group(runner, ids))
        assert len(transport.requests) == before
    elif mode == "changed":
        with factory() as db:
            run = db.get(Run, ids[-1])
            run.run_config = {
                **run.run_config,
                "test_model": {**run.run_config["test_model"], "json_output": True},
            }
            db.commit()
        with pytest.raises(ValueError, match="发生变化"):
            asyncio.run(accept_frozen_group(runner, ids))
        assert len(transport.requests) == before
    elif mode == "retry":
        transport.retry_at = before + 1
        with pytest.raises(ResourceBudgetExhausted, match="max_target_calls"):
            asyncio.run(accept_frozen_group(runner, ids))
        assert len(transport.requests) == before + 7  # Can't fit the remaining pair.
        for ident in ids:
            report = client.get(f"/api/runs/{ident}/report").json()
            assert json.loads(report["summary"])["recommendation"] == "acceptance_incomplete"
            usage = report["resource_consumption"]["failed_cohort_budget"]
            assert usage["calls"] == {"target": 7} and usage["retries_included"] == 1
            assert not report["recommended_candidate_id"]
        with pytest.raises(ValueError, match="尚未完成"):
            asyncio.run(accept_frozen_group(runner, ids))
    else:
        result = asyncio.run(accept_frozen_group(runner, ids))
        assert len(transport.requests) == before + 6
        assert result["unchanged"] == ["D"] and result["pairs"]["D-C"]["regressed"] == 2
        assert result["accuracy"]["D"] == result["accuracy"]["A"]


@pytest.mark.parametrize("engine,limit,used", [("legacy", 15, 8), ("gepa", 9, 2)])
def test_next_search_batch_must_fit(web, engine, limit, used):
    if engine == "gepa":
        pytest.importorskip("gepa")
    _, _, transport, execute = web
    _, summary, report = execute(payload(engine, max_target_calls=limit))
    assert len(transport.requests) == used
    assert report["stop_reason_detail"] == "budget_exhausted:max_target_calls"
    assert summary["validation_winner_id"] is None


def test_repeated_minibatches_only_in_search_history(web):
    pytest.importorskip("gepa")
    client, _, _, execute = web
    ident, summary, report = execute({**payload(defer_locked=False), "max_rounds": 3})
    assert summary["locked_test_passed"] is True
    cid = report["recommended_candidate_id"]
    review = client.get(f"/api/runs/{ident}/candidates/{cid}/review")
    assert review.status_code == 200
    assert {row["split"] for row in review.json()["rows"]} == {"validation", "holdout"}
    assert len(report["candidate_comparison"]["search"]["attempts"]) == 3
    assert len(client.get(f"/api/runs/{ident}/config").json()["test_cases"]) == 8


def test_rejected_proposal_is_not_scored_on_validation(web):
    pytest.importorskip("gepa")
    _, _, transport, execute = web
    transport.proposal = "Return the identifier as an integer."
    _, summary, report = execute(payload())
    assert summary["validation_winner_id"] is None
    candidate = report["candidate_comparison"]["candidates"][0]
    assert candidate["rejection_reason"] and candidate["composite_score"] is None
    assert report["candidate_comparison"]["search"]["metric_calls"] == 8


def test_actual_http_retry_counts_and_can_exhaust_budget(web, monkeypatch):
    pytest.importorskip("gepa")
    from packages.loop_core.budget import ResourceBudgetExhausted

    async def no_sleep(_):
        pass

    monkeypatch.setattr("packages.loop_core.llm_client.asyncio.sleep", no_sleep)
    _, factory, transport, execute = web
    transport.retry_at = 1
    _, summary, report = execute(payload(max_target_calls=10))
    usage = report["resource_consumption"]
    assert usage["target_calls"] == 3 and usage["retries_included"] == 1
    assert len(transport.requests) == 3 and summary["total_rounds"] == 0
    transport.retry_at = 3 + 2 + 3 + 1
    with pytest.raises(ResourceBudgetExhausted, match="max_optimizer_calls"):
        execute(payload(max_optimizer_calls=1))
    with factory() as db:
        failed = db.query(Run).order_by(Run.id.desc()).first()
        assert failed.phase.value == "failed"
        assert failed.run_config["failed_budget"]["calls"] == {"target": 5, "gepa_reflect": 1}
        assert not failed.reports
    assert len(transport.requests) == transport.retry_at


def test_real_background_entrypoint_with_offline_transport(web, monkeypatch):
    pytest.importorskip("gepa")
    client, _, transport, _ = web
    finished = Event()

    def cleaned(ident):
        clear_run_secrets(ident)
        finished.set()

    monkeypatch.setattr(optimization, "clear_run_secrets", cleaned)
    monkeypatch.setattr(optimization, "_run_in_background", START_BACKGROUND)
    assert client.get("/api/optimization/optimizers").json()["gepa"] == "0.1.4"
    ident = client.post("/api/optimization/run", json=payload(defer_locked=False)).json()["run_id"]
    assert finished.wait(timeout=20)
    report = client.get(f"/api/runs/{ident}/report").json()
    summary = json.loads(report["summary"])
    assert summary["optimizer_engine"] == "gepa" and summary["optimizer_selection"] == "pareto"
    assert summary["locked_test_passed"] and len(transport.requests) == 15
    assert len(transport.requests) == report["resource_consumption"]["target_calls"] + 1


def test_prevented_locked_batch_does_not_promote(web):
    pytest.importorskip("gepa")
    _, _, transport, execute = web
    _, summary, report = execute(payload(defer_locked=False, max_target_calls=13))
    assert summary["validation_winner_id"] and summary["locked_test_passed"] is None
    assert summary["locked_test_incomplete_reason"] == "budget_exhausted:max_target_calls"
    assert not summary["locked_test_regression_violations"]
    assert summary["recommendation"] == "keep_baseline"
    assert report["stop_reason_detail"] == "budget_exhausted:max_target_calls"
    assert len(transport.requests) == 11  # No partial holdout started.


def test_default_web_request_remains_legacy(web):
    _, _, transport, execute = web
    body = payload()
    del body["optimizer"]
    _, summary, report = execute(body)
    assert summary["optimizer_engine"] == "legacy"
    assert summary["locked_test_passed"] and report["recommended_candidate_id"]
    assert len(transport.requests) == 22


def test_demo_route_runs_only_fixed_local_inputs(web):
    pytest.importorskip("gepa")
    client, factory, transport, _ = web
    response = client.post("/api/optimization/reflection-demo")
    assert response.status_code == 200
    demo = response.json()
    assert demo["source"] == "offline_simulation" and not demo["external_requests"]
    assert demo["standard"]["simulated_gate_passed"] and demo["contrastive"]["simulated_gate_passed"]
    assert not transport.requests
    with factory() as db:
        assert db.query(Run).count() == db.query(Execution).count() == 0


def test_contrastive_request_only_changes_training_feedback(web):
    pytest.importorskip("gepa")
    _, factory, transport, execute = web
    body = payload(defer_locked=False, reflection="contrastive")
    # With split seed 15 and optimizer seed 13 the first parent sees 7, 1, 8.
    for i, row in enumerate(body["test_cases"], 1):
        row["question"] = f"Sales reference number Record-{i}!"
        if i == 8:
            row["expected_answer"] = "8"
    ident, summary, report = execute(body)
    assert summary["reflection_mode"] == "contrastive"
    trace = report["candidate_comparison"]["search"]
    first = trace["attempts"][0]
    assert first["reflection_usage"]["input_tokens"] == 5
    assert first["reflection_usage"]["output_tokens"] == 2
    assert len(first["contrasts"]) == 2
    assert all(p["success_position"] == 5 for p in first["contrasts"])
    requests = [r for r in transport.requests if r["model"] == "optimizer"]
    assert len(requests) == 1
    text = requests[0]["messages"][-1]["content"]
    assert text.count("correct Example 3") == 2 and text.count("Record-8!") == 1
    assert first["reflection_usage"]["input_chars"] == len(text)
    with factory() as db:
        split = db.get(Run, ident).run_config["dataset_split"]
        for i in split["validation_ids"] + split["locked_test_ids"]:
            case = db.get(Case, i)
            assert case.question not in text and case.expected_answer not in text


def test_two_real_gepa_iterations_persist_lineage(web):
    pytest.importorskip("gepa")
    client, _, transport, execute = web
    transport.proposal = [CHILD + " Apply only below 4.", CHILD]
    ident, summary, report = execute({**payload(selection="current_best"), "max_rounds": 2})
    first, second = report["candidate_comparison"]["candidates"]
    assert first["composite_score"] == 0.5 and second["composite_score"] == 1
    assert first["parent_candidate_id"] is None
    assert second["parent_candidate_id"] == first["candidate_id"]
    assert summary["validation_winner_id"] == second["candidate_id"]
    assert "only below 4" in second["diff"]
    assert (
        client.get(f"/api/runs/{ident}/candidates/{first['candidate_id']}/review").status_code
        == 200
    )


def test_g04_two_outcomes_share_first_proposal_and_deduplicate_gate(web, monkeypatch):
    pytest.importorskip("gepa")
    client, factory, transport, _ = web

    def forbid(*args, **kwargs):
        pytest.fail("offline demo touched the model client")

    monkeypatch.setattr(LLMClient, "chat", forbid)
    response = client.post("/api/optimization/search-value-demo")
    assert response.status_code == 200
    result = response.json()
    assert result["external_requests"] == 0 and result["source"] == "offline_simulation"
    early, later = result["scenarios"]
    for arm in (early, later):
        gate = arm["acceptance"]
        assert gate["distinct"] == 3 and gate["calls"] == 12
        assert gate["pairs"]["S-P0"]["fixed"] == 1
        assert gate["pairs"]["GK-S"]["fixed"] == 1
        assert arm["direct"]["misses"] == 4
        assert arm["first"]["usage"]["optimizer_calls"] == 1
        assert arm["first"]["usage"] == arm["arms"]["G1"]["usage"]
        assert arm["total"]["optimizer_calls"] == arm["arms"]["GK"]["usage"]["optimizer_calls"] + 1
        assert arm["total"]["units"] == (
            arm["arms"]["GK"]["usage"]["units"] + arm["direct"]["exclusive"]["units"]
            + gate["units"]
        )
    assert early["arms"]["GK"]["shared_with"] == "G1"
    assert early["increment"]["target_calls"] == 3
    assert early["acceptance"]["pairs"]["GK-G1"]["net_pp"] == 0
    assert later["first"]["reason"] == "regression"
    assert later["arms"]["G1"]["shared_with"] == "P0"
    assert later["rounds"][1]["selected"]
    assert later["acceptance"]["pairs"]["GK-G1"]["fixed"] == 2
    assert later["increment"]["optimizer_calls"] == 1
    assert not transport.requests
    with factory() as db:
        assert db.query(Run).count() == db.query(Execution).count() == 0


@pytest.mark.parametrize("perfect", [True, False])
def test_g04_skipped_batches_do_not_count_as_proposals(web, perfect):
    pytest.importorskip("gepa")
    _, _, _, execute = web
    body = {**payload(), "max_rounds": 2}
    for i, row in enumerate(body["test_cases"], 1):
        if perfect or i in {7, 1, 8}:
            row["expected_answer"] = str(i)
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    first = trace["first_proposal"]
    assert trace["attempts"][0]["decision"] == "all_scores_perfect"
    assert first["round"] == (None if perfect else 2)
    assert first["usage"] == trace["attempts"][-1]["cumulative_usage"]
    if perfect:
        assert first["reason"] == "no_proposal" and not first["usage"]["optimizer_calls"]


def test_g04_first_batch_rejection_falls_back_without_validation(web):
    pytest.importorskip("gepa")
    _, _, transport, execute = web
    transport.proposal = "Return the identifier as an integer."
    _, _, report = execute(payload())
    first = report["candidate_comparison"]["search"]["first_proposal"]
    assert first["reason"] == "batch_rejected" and first["delivered_id"] is None
    assert first["usage"]["target_calls"] == 8
