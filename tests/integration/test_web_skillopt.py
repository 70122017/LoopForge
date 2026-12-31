"""Run the real 0.2.0 trainer via the website. Only model HTTP is simulated."""

import asyncio
import json
from functools import partial
from importlib import metadata
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from apps.api.app.api.routes import evaluations, optimization, runs
from apps.api.app.core.database import Base, get_db
from apps.api.app.models import Candidate, Execution, Run
from packages.loop_core.llm_client import LLMClient
from packages.loop_core.runner import LoopRunner
from packages.loop_core.runtime_secrets import clear_run_secrets

OLD = "Return the ID."
NEW = "Return the ID padded to three digits."
BAD = "Return the ID padded to three digits, except group A."
PARTIAL = "Return the ID padded to three digits for even IDs."
START_BACKGROUND = optimization._run_in_background


def payload(kind="prompt", rounds=1, **limits):
    rows = []
    for split, numbers in [
        ("train", [1, 2, 3, 4]),
        ("validation", [5, 6, 7]),
        ("locked_test", [8, 9]),
    ]:
        for n in numbers:
            rows.append(
                {
                    "partition": split,
                    "family_id": str(n),
                    "question": f"{split}-ID-width-{'A' if n in (1, 5, 8) else 'B'}-{n}",
                    "expected_answer": f"{n:03}",
                }
            )
    return {
        "task_name": "Offline integration",
        "artifact_type": kind,
        "run_mode": "optimize",
        # This fixture replays the original single-epoch requests and response schemas.
        "optimizer": {"engine": "skillopt", "skillopt_profile": "legacy", **limits},
        "prompt_content": ("# ID formatting\n\n" if kind == "skill" else "") + OLD,
        "optimization_goal": "Preserve width",
        "test_cases": rows,
        "max_rounds": rounds,
        "grader": {"kind": "exact"},
        "adapter_type": "llm_classifier",
        "llm": {"api_base": "https://offline.invalid", "model_name": "optimizer"},
        "test_llm": {"api_base": "https://offline.invalid", "model_name": "target"},
    }


class Models:
    """Return scored output and respond to the upstream JSON edit schemas."""

    def __init__(self):
        self.requests = []
        self.proposals = [NEW]
        self.break_locked = False
        self.combine = False
        self.rank_indices = [1, 2]
        self.respond = None
        self.patches = []

    def __call__(self, request):
        assert request.url.host == "offline.invalid"
        body = json.loads(request.content)
        self.requests.append(body)
        system, user = [m["content"] for m in body["messages"]]
        if "update-size controller" in system:
            assert "proposed_update_items=" in user
            assert "validation-" not in user and "locked_test" not in user
            assert "previous_rejection" not in user and "budget=" not in user
            answer = json.dumps(
                {"learning_rate": 2 if self.combine else 1, "reasoning": "evidence"}
            )
        elif self.respond:
            answer = self.respond(body["model"], system, user)
        elif body["model"] == "target":
            n = int(user.split("-")[-1])
            correct = "-A-" in user
            if BAD in system:
                correct = not correct
            elif PARTIAL in system:
                correct = correct or n % 2 == 0
            elif NEW in system:
                correct = not self.break_locked or not user.startswith("locked")
            answer = f"{n:03}" if correct else str(n)
        else:
            if "Trajectories" in user:
                assert "Preserve width" in user and "Produce at most L=4" in user
            assert "locked_test-" not in user and "validation-" not in user
            if "Failed Trajectories" in user:
                assert "train-" in user and "Hidden Reference" in user
                replacement = self.proposals.pop(0)
                current = user.split("## Edit")[0]
                target = next((v for v in (PARTIAL, BAD) if v in current), OLD)
                edits = (
                    []
                    if not replacement
                    else [
                        {
                            "op": "replace",
                            "target": target,
                            "content": replacement,
                        }
                    ]
                )
                self.patches.extend(edits)
                answer = json.dumps({"patch": {"reasoning": "format", "edits": edits}})
            elif "Successful Trajectories" in user:
                edits = (
                    [
                        {
                            "op": "replace",
                            "target": "Keep the prefix.",
                            "content": "Preserve width.",
                        }
                    ]
                    if self.combine
                    else []
                )
                self.patches.extend(edits)
                answer = json.dumps({"patch": {"reasoning": "preserve", "edits": edits}})
            elif self.combine and "Two pre-merged patch groups" in user:
                answer = json.dumps(
                    {
                        "edits": [
                            {"op": "append", "content": "Unwanted."},
                            *self.patches,
                        ]
                    }
                )
            elif self.combine and "0-based indices" in user:
                answer = json.dumps({"selected_indices": self.rank_indices, "reasoning": "rank"})
            else:
                raise AssertionError(user[:150])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )


@pytest.fixture
def site(monkeypatch):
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

    models = Models()
    queued = []

    async def client_for(self):
        if self._client is None:
            self._client = httpx.AsyncClient(transport=httpx.MockTransport(models))
        return self._client

    app.dependency_overrides[get_db] = db
    monkeypatch.setattr(optimization, "SessionLocal", factory)
    monkeypatch.setattr(optimization, "_run_in_background", queued.append)
    monkeypatch.setattr(LLMClient, "_get_client", client_for)
    monkeypatch.setattr(
        "packages.loop_core.runner.resolve_model_api_key", lambda *a, **kw: "offline"
    )
    with TestClient(app) as client:

        def execute(body):
            pytest.importorskip("skillopt")
            created = client.post("/api/optimization/run", json=body).json()
            assert "run_id" in created, created
            ident = created["run_id"]
            assert queued == [ident]
            asyncio.run(LoopRunner(factory).execute(ident))
            report = client.get(f"/api/runs/{ident}/report").json()
            return ident, json.loads(report["summary"]), report

        yield client, factory, models, execute
    for ident in queued:
        clear_run_secrets(ident)
    engine.dispose()


@pytest.fixture
def archived_site(site, monkeypatch):
    """Reproduce archived website runs which predate official-only selection."""
    from packages.loop_core import runner

    monkeypatch.setattr(
        runner,
        "run_skillopt",
        partial(runner.run_skillopt, official_gate=False, archived_evidence=True),
    )
    return site


@pytest.mark.parametrize("kind", ["prompt", "skill"])
def test_training_and_acceptance(site, kind):
    client, factory, models, execute = site
    body = payload(kind)
    ident, summary, report = execute(body)
    assert client.get("/api/optimization/optimizers").json()["skillopt"] == "0.2.0"
    assert summary["optimizer_engine"] == "skillopt" and summary["optimizer_version"] == "0.2.0"
    assert summary["locked_test_passed"] and summary["recommendation"] == "use_candidate"
    assert report["recommended_content"] == body["prompt_content"].replace(OLD, NEW)
    search = report["candidate_comparison"]["search"]
    assert search["upstream"]["accepted"] == 1 and search["upstream"]["steps"] == 1
    assert search["attempts"][0]["fixed"] == [6, 7]
    assert search["attempts"][0]["parent_candidate_id"] is None
    assert search["evidence_version"] == 1
    assert search["attempts"][0]["ranking"] == {
        "mode": "not_required",
        "selected_indices": [0],
        "details": None,
    }
    assert all("failures" not in b for b in search["batches"] if b["partition"] == "validation")
    dev = next(b for b in search["batches"] if b["partition"] == "train")
    assert [f["fail_reason"] for f in dev["failures"]] == ["wrong_answer"] * 3
    assert sum(str(r).count("Failure reason: wrong_answer") for r in models.requests) == 3
    assert [b["partition"] for b in search["batches"]] == [
        "validation",
        "train",
        "train",
        "validation",
    ]
    usage = report["resource_consumption"]
    assert usage["target_calls"] == 18 and usage["optimizer_calls"] == 3
    assert len(models.requests) == 21 and usage["total_tokens"] == 147
    assert all("locked_test" not in str(r) for r in models.requests[:-4])
    assert all("locked_test" in str(r) for r in models.requests[-4:])
    with factory() as db:
        assert db.get(Run, ident).task.artifact_type.value == kind
        assert db.query(Execution).count() == 18
        version = db.get(Candidate, report["recommended_candidate_id"]).artifact_version
        assert version.parent_version_id == search["attempts"][0]["parent_version_id"]
        candidate = {"version_id": version.id, "content": version.content}
    review = client.get(f"/api/runs/{ident}/candidates/{report['recommended_candidate_id']}/review")
    assert review.status_code == 200 and len(review.json()["rows"]) == 5
    rows = review.json()["rows"]
    receipt = {
        "type": kind,
        "seed": body["prompt_content"],
        "goal": body["optimization_goal"],
        "development": body["test_cases"][:4],
        "candidate": candidate,
        "search": search,
        "comparison": [
            {key: row[key] for key in ("id", "split", "baseline", "candidate", "outcome")}
            for row in rows
        ],
        "summary": {
            key: summary[key]
            for key in (
                "optimizer_engine",
                "optimizer_version",
                "grader",
                "dataset_hash",
                "validation_winner_id",
                "locked_test_baseline_score",
                "locked_test_candidate_score",
                "locked_test_passed",
                "recommendation",
            )
        },
        "stop": report["stop_reason_detail"],
        "final": report["recommended_content"],
        "target_calls": usage["target_calls"],
        "optimizer_calls": usage["optimizer_calls"],
        "tokens": usage["total_tokens"],
    }
    archive = (
        Path(__file__).resolve().parents[2] / "docs/checkpoints/2026-12-22/skillopt-offline.json"
    )
    records = json.loads(archive.read_text(encoding="utf-8"))["runs"]
    # Phase one did not re-run proposals on development. Keep that evidence intact
    # and compare only outcomes and versions invariant under the protocol change.
    old = next(record for record in records if record["type"] == kind)
    assert receipt["optimizer_calls"] == old["optimizer_calls"] + 1
    assert search["review_protocol"] == "autonomous_patch_v2"
    assert search["attempts"][0]["lr_decision"]["learning_rate"] == 1
    for key in ("seed", "candidate", "comparison", "final"):
        assert receipt[key] == old[key]
    assert search["upstream"] == old["search"]["upstream"]
    assert usage["target_calls"] == old["target_calls"] + len(body["test_cases"][:4])


def test_accepted_despite_regression_is_next_parent(site):
    client, _, models, execute = site
    models.proposals = [BAD, NEW]
    ident, _, report = execute(payload("skill", rounds=2))
    trace = report["candidate_comparison"]["search"]
    first, second = trace["attempts"]
    assert first["upstream_action"] == "accept_new_best"
    assert trace["selection"] == "skillopt.evaluate_gate:hard"
    assert first["decision"] == "accepted" and first["regressed"] == [5]
    assert first["site_regression_passed"] is False
    assert "feedback_received" not in second
    assert (
        second["decision"] == "accepted" and second["parent_candidate_id"] == first["candidate_id"]
    )
    assert trace["upstream"]["rejected"] == 0 and trace["upstream"]["best"] == 2
    assert any("Previous Steps in This Epoch" in str(r) and BAD in str(r) for r in models.requests)
    assert (
        client.get(f"/api/runs/{ident}/candidates/{second['candidate_id']}/review").status_code
        == 200
    )


def test_keep_successful_parent(site):
    _, _, models, execute = site
    models.proposals = [PARTIAL, NEW]
    _, _, report = execute(payload(rounds=2))
    first, second = report["candidate_comparison"]["search"]["attempts"]
    assert first["decision"] == second["decision"] == "accepted"
    assert second["parent_candidate_id"] == first["candidate_id"]
    assert first["fixed"] == [6] and second["fixed"] == [7]
    assert report["recommended_content"] == NEW


def test_uploaded_skill_keeps_crlf(site):
    _, _, _, execute = site
    content = "# 编号格式\r\n\r\n" + OLD + "\r\n"
    _, _, report = execute({**payload("skill"), "prompt_content": content})
    assert report["recommended_content"] == content.replace(OLD, NEW)


@pytest.mark.parametrize(
    "indices,mode", [([1, 2], "ranked"), ([1, 1, 99, 2], "ranked"), ([99], "fallback")]
)
def test_real_merge_and_rank(site, indices, mode):
    _, _, models, execute = site
    models.combine = True
    models.rank_indices = indices
    _, _, report = execute({**payload(), "prompt_content": OLD + "\n\nKeep the prefix."})
    step = report["candidate_comparison"]["search"]["attempts"][0]
    ranking = step["ranking"]
    assert step["calls"][-1]["requested_indices"] == indices
    assert step["calls"][-1]["reasoning"] == "rank"
    assert ranking["mode"] == mode
    assert ranking["selected_indices"] == ([1, 2] if mode == "ranked" else [0, 1])
    assert [step["merged_edits"][i] for i in ranking["selected_indices"]] == step["edits"]
    if mode == "ranked":
        assert ranking["details"] == {"selected_indices": indices, "reasoning": "rank"}
        assert report["recommended_content"].strip() == NEW + "\n\nPreserve width."
    usage = report["resource_consumption"]["budget"]["calls"]
    assert usage == {
        "target": 18,
        "skillopt_analyst": 2,
        "skillopt_merge": 1,
        "skillopt_lr_autonomous": 1,
        "skillopt_ranking": 1,
    }


def test_background_auto_split(site, monkeypatch):
    pytest.importorskip("skillopt")
    client, _, models, _ = site
    finished = Event()

    def cleanup(ident):
        clear_run_secrets(ident)
        finished.set()

    monkeypatch.setattr(optimization, "_run_in_background", START_BACKGROUND)
    monkeypatch.setattr(optimization, "clear_run_secrets", cleanup)
    body = payload("skill")
    for row in body["test_cases"]:
        del row["partition"], row["family_id"]
        row["question"] = (
            "train-ID-width-"
            + ("A-" if row["expected_answer"] == "001" else "B-")
            + row["expected_answer"]
        )
    created = client.post("/api/optimization/run", json=body).json()
    assert finished.wait(timeout=30)
    report = client.get(f"/api/runs/{created['run_id']}/report").json()
    assert json.loads(report["summary"])["locked_test_passed"]
    assert report["recommended_content"] == "# ID formatting\n\n" + NEW
    assert len(models.requests) == 21


def test_native_first_match_is_evaluated(site):
    _, _, _, execute = site
    body = {**payload(rounds=3), "prompt_content": OLD + "\n\n" + OLD}
    _, summary, report = execute(body)
    assert summary["total_candidates"] == 1
    attempt = report["candidate_comparison"]["search"]["attempts"][0]
    assert attempt["edit_statuses"] == ["applied_replace"]
    assert attempt["decision"] == "accepted"
    assert report["recommended_content"] == NEW + "\n\n" + OLD
    assert report["candidate_comparison"]["search"]["upstream"]["steps"] == 3


def test_already_correct_still_runs_native_success_reflection(site):
    _, _, models, execute = site
    _, summary, report = execute({**payload(rounds=3), "prompt_content": NEW})
    assert report["candidate_comparison"]["search"]["upstream"]["steps"] == 3
    assert summary["total_candidates"] == 0
    assert report["resource_consumption"]["optimizer_calls"] == 3
    assert len(models.requests) == 10 and "locked_test-" not in str(models.requests)


def test_no_support_stops_without_unsealing(site):
    _, _, models, execute = site
    models.proposals = [None] * 3
    _, summary, report = execute(payload(rounds=3))
    assert summary["total_rounds"] == 3 and summary["total_candidates"] == 0
    assert summary["recommendation"] == "keep_baseline" and summary["locked_test_passed"] is None
    assert report["stop_reason_detail"] == "no_supported_prompt_change"
    assert "locked_test" not in str(models.requests)


def test_locked_regression_keeps_original(site):
    client, _, models, execute = site
    models.break_locked = True
    ident, summary, report = execute(payload())
    display = client.get(f"/api/runs/{ident}/report?include_delivery=true").json()
    assert display.pop("original_content") == OLD
    assert display == report and "receipt_audit" not in display
    assert summary["validation_winner_id"] and summary["locked_test_passed"] is False
    assert not report["recommended_candidate_id"] and summary["recommendation"] == "keep_baseline"


@pytest.mark.parametrize("limit,expected", [("max_target_calls", 3), ("max_optimizer_calls", 8)])
def test_enforce_budget(site, limit, expected):
    _, _, models, execute = site
    _, summary, report = execute(payload(**{limit: 3 if limit == "max_target_calls" else 1}))
    assert len(models.requests) == expected
    assert report["stop_reason_detail"] == f"budget_exhausted:{limit}"
    assert report["resource_consumption"]["total_tokens"] == 7 * expected
    assert (
        "locked_test" not in str(models.requests) and summary["recommendation"] == "keep_baseline"
    )


def test_token_limit_in_the_middle_of_validation(site):
    _, factory, models, execute = site
    _, summary, report = execute({**payload(), "max_tokens": 77})
    assert len(models.requests) == 11
    assert report["stop_reason_detail"] == "budget_exhausted:max_tokens"
    assert summary["recommendation"] == "keep_baseline" and summary["total_candidates"] == 1
    assert report["candidate_comparison"]["candidates"][0]["rejection_reason"] == "budget_exhausted"
    assert "locked_test" not in str(models.requests)
    with factory() as db:
        assert db.query(Candidate).one().status.value == "filtered"


def test_invalid_request_and_missing_dependency(site, monkeypatch):
    client, _, models, _ = site
    url = "/api/optimization/run"
    for kw in [
        {"adapter_type": "mock"},
        {"run_mode": "compare"},
        {"grader": {"kind": "judge"}},
        {"test_cases": payload()["test_cases"][:4]},
    ]:
        assert "error" in client.post(url, json={**payload(), **kw}).json()
    assert client.post(url, json=payload(selection="pareto")).status_code == 422
    monkeypatch.setattr("packages.optimizers.metadata.version", lambda name: "0.0.1")
    assert "0.2.0" in client.post(url, json=payload()).json()["error"]

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr("packages.optimizers.metadata.version", missing)
    assert "未安装" in client.post(url, json=payload()).json()["error"]
    assert not models.requests


@pytest.mark.parametrize("section", ["## 输出格式", "## 权限", "user"])
def test_only_explicit_fragments_are_locked(site, section):
    _, _, models, execute = site
    body = payload("skill")
    if section == "user":
        body["optimizer"]["protected_text"] = [OLD]
    else:
        body["prompt_content"] = "# ID formatting\n\n" + section + "\n" + OLD
    _, summary, report = execute(body)
    step = report["candidate_comparison"]["search"]["attempts"][0]
    if section != "user":
        assert step["decision"] == "accepted" and summary["total_candidates"] == 1
        assert NEW in report["recommended_content"]
        return
    assert step["decision"] == "unsafe_edit" and summary["total_candidates"] == 0
    assert "locked_test-" not in str(models.requests)


@pytest.mark.parametrize(
    "mode", ["gate", "budget", "unsafe", "empty", "ordinary", "sar", "sar_slow"]
)
def test_offline_epoch_gate(site, monkeypatch, mode):
    from packages.loop_core import runner

    monkeypatch.setattr(
        runner,
        "run_skillopt",
        partial(
            runner.run_skillopt,
            epochs=3,
            skill_aware=mode.startswith("sar"),
            slow_samples=0 if mode in {"ordinary", "sar"} else 3,
        ),
    )
    _, _, models, execute = site
    guidance = iter(
        [{"unsafe": "## 权限", "empty": ""}.get(mode, "Use padding."), "Remove padding."]
    )
    proposals = iter(["First.", "Second.", "Third."])

    def respond(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            correct = (
                n in (1, 5, 8)
                or ("Second." in system and n in (2, 6))
                or ("Use padding." in system and n in (3, 7, 9))
            )
            return f"{n:03}" if correct else str(n)
        assert "validation-" not in user and "locked_test-" not in user
        if "strategic skill advisor" in system:
            assert "train-" in user and "(trajectory not available)" not in user
            assert "trajectory read error" not in user
            return json.dumps({"reasoning": "cases", "slow_update_content": next(guidance)})
        edits = (
            [{"op": "append", "content": next(proposals)}] if "Failed Trajectories" in user else []
        )
        return json.dumps({"patch": {"reasoning": "format", "edits": edits}})

    models.respond = respond
    limits = {"max_target_calls": 25} if mode == "budget" else {}
    _, _summary, report = execute(payload("skill", rounds=3, **limits))
    search = report["candidate_comparison"]["search"]
    attempts = search["attempts"]
    assert attempts[1]["decision"] == "accepted"
    if mode in {"ordinary", "sar"}:
        assert not search["slow_updates"] and search["steps_per_epoch"] == 1
        assert search["upstream"]["steps"] == 3
        assert attempts[2]["parent_candidate_id"] == attempts[1]["candidate_id"]
        return
    a = search["slow_updates"][0]
    assert a["previous_version_id"] == search["placeholder_version_id"]
    assert a["parent_candidate_id"] == attempts[1]["candidate_id"]
    if mode == "budget":
        assert a["decision"] == "budget_exhausted" and "rollout_prev" not in a
        assert report["stop_reason_detail"] == "budget_exhausted:max_target_calls"
        return
    pairs = [x for x in search["batches"] if x["partition"].startswith("rollout_")]
    assert pairs[0]["case_ids"] == pairs[1]["case_ids"] == a["case_ids"]
    assert set(a["case_ids"]) <= {1, 2, 3, 4} and len(set(a["case_ids"])) == 3
    assert set(a["rollout_prev"]).isdisjoint(a["rollout_curr"])
    assert {x["case_id"] for x in a["pairs"]} == set(a["case_ids"])
    assert a["calls"][0]["stage"] == "slow_update" and a["calls"][0]["tokens"] == 7
    if mode == "unsafe":
        assert a["decision"] == "insufficient_gain" and a["upstream_action"] == "reject"
        assert "candidate_id" in a and search["training_complete"]
        return
    a, b = search["slow_updates"]
    if mode == "empty":
        assert a["decision"] == "no_content"
        assert attempts[2]["parent_candidate_id"] == attempts[1]["candidate_id"]
        return
    assert attempts[1]["round"] == a["round"] and attempts[1]["candidate_id"] != a["candidate_id"]
    assert search["upstream"]["best_origin"] == "slow_update_epoch_02"
    assert search["upstream"]["best_version_id"] == attempts[2]["parent_version_id"]
    assert a["decision"] == "accepted" and b["decision"] == "insufficient_gain"
    assert search["attempts"][2]["parent_candidate_id"] == a["candidate_id"]
    assert "Use padding." in report["recommended_content"]


def test_offline_epoch_six_steps(site, monkeypatch):
    """Empty guidance must not overwrite the validation best with a placeholder."""
    from packages.loop_core import runner

    monkeypatch.setattr(
        runner, "run_skillopt", partial(runner.run_skillopt, epochs=3, slow_samples=4)
    )
    _, _, models, execute = site

    def respond(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            return f"{n:03}" if n in (1, 5, 8) else str(n)
        assert "validation-" not in user and "locked_test-" not in user
        if "strategic skill advisor" in system:
            return json.dumps({"slow_update_content": ""})
        return json.dumps({"patch": {"edits": []}})

    models.respond = respond
    _, summary, report = execute(payload("skill", rounds=6))
    search = report["candidate_comparison"]["search"]
    assert [a["epoch"] for a in search["attempts"]] == [1, 1, 2, 2, 3, 3]
    assert [a["round"] for a in search["slow_updates"]] == [4, 6]
    assert search["upstream"]["best_version_id"] != search["upstream"]["current_version_id"]
    assert search["upstream"]["current_version_id"] == search["placeholder_version_id"]
    assert summary["recommendation"] == "keep_baseline"
    assert "locked_test" not in str(models.requests)


def test_bad_minibatch_does_not_end_site_training(site):
    _, _, models, execute = site
    bad = ['{"patch":{"edits":[{"op":"insert_after":"typo"}]}}', '{"success_patterns":[]}']

    def reply(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            return f"{n:03}" if "-A-" in user or NEW in system else str(n)
        if bad:
            return bad.pop(0)
        edits = (
            [{"op": "replace", "target": OLD, "content": NEW}]
            if "Failed Trajectories" in user
            else []
        )
        return json.dumps({"patch": {"edits": edits}})

    models.respond = reply
    _, _, report = execute(payload("skill", rounds=2))
    trace = report["candidate_comparison"]["search"]
    first, second = trace["attempts"]
    assert first["decision"] == "skip_no_patches"
    assert [c["response_issue"]["code"] for c in first["calls"]] == [
        "invalid_json",
        "missing_field",
    ]
    assert second["parent_candidate_id"] is None and second["decision"] == "accepted"
    assert trace["upstream"]["accepted"] == 1
    assert report["recommended_content"] == payload("skill")["prompt_content"].replace(OLD, NEW)


@pytest.mark.parametrize("mode", ["notes", "reject", "compact", "invalid", "budget", "unsafe"])
def test_offline_skill_aware(site, monkeypatch, mode):
    from packages.loop_core import runner

    monkeypatch.setattr(
        runner,
        "run_skillopt",
        partial(
            runner.run_skillopt,
            skill_aware=True,
            consolidate_threshold=0 if mode in ("notes", "reject", "unsafe") else 1,
        ),
    )
    _, _, models, execute = site
    proposals = iter([BAD if mode == "reject" else None, PARTIAL])
    notes = iter(
        [
            ["<!-- APPENDIX_END -->"]
            if mode == "unsafe"
            else ["First reminder.", "Other reminder."],
            ["Final reminder."],
        ]
    )

    def respond(model, system, user):
        if model == "target":
            n = int(user.split("-")[-1])
            correct = n in (1, 5, 8) or (PARTIAL in system and n in (2, 6, 9))
            if "locked_test" in user:
                assert "Final reminder." not in system and BAD not in system
            return f"{n:03}" if correct else str(n)
        assert "validation-" not in user and "locked_test-" not in user
        if "## Current Execution Notes" in user:
            if mode == "invalid" or "Final reminder." in user:
                return "unparseable"
            return json.dumps({"appendix_notes": ["Compact reminder."]})
        if "Failed Trajectories" in user:
            assert "EXECUTION_LAPSE" in system
            replacement = next(proposals)
            reply = {"appendix_notes": next(notes)}
            if replacement:
                reply["patch"] = {
                    "reasoning": "format",
                    "edits": [{"op": "replace", "target": OLD, "content": replacement}],
                }
            return json.dumps(reply)
        assert "Successful Trajectories" in user
        return json.dumps({"patch": {"edits": [], "reasoning": "ok"}})

    models.respond = respond
    limits = {"max_optimizer_calls": 2} if mode == "budget" else {}
    body = payload("skill", rounds=2, **limits)
    if mode == "notes":
        body["prompt_content"] = body["prompt_content"].replace("\n", "\r\n")
    _, _, report = execute(body)
    search = report["candidate_comparison"]["search"]
    attempts = search["attempts"]
    assert search["skill_aware"]
    assert report["resource_consumption"]["total_tokens"] == 7 * len(models.requests)
    if mode == "budget":
        assert len(attempts) == 1 and "locked_test" not in str(models.requests)
        assert report["stop_reason_detail"] == "budget_exhausted:max_optimizer_calls"
        return
    if mode == "unsafe":
        assert attempts[0]["appendix_checks"][-1]["marker_warning"]
        assert search["training_complete"]
    initial, first, last = search["appendix"]
    assert attempts[0]["decision"] == (
        "insufficient_gain" if mode == "reject" else "skip_no_patches"
    )
    assert first["best_version_id"] == initial["parent_version_id"]
    assert first["version_id"] == attempts[1]["parent_version_id"] != initial["version_id"]
    assert attempts[1]["parent_candidate_id"] is None
    assert attempts[1]["decision"] == "accepted"
    assert attempts[1]["validation_reference_version_id"] == initial["parent_version_id"]
    assert "development" not in attempts[1]["from_original"]
    assert "from_initial_working_development" in attempts[1]
    assert last["version_id"] == search["upstream"]["current_version_id"]
    assert last["best_version_id"] == search["upstream"]["best_version_id"] != last["version_id"]
    best = report["recommended_content"]
    assert "Final reminder." not in best and PARTIAL in best and BAD not in best
    if mode != "unsafe":
        assert ("Compact reminder." if mode == "compact" else "First reminder.") in best
    assert any(c["stage"] == "appendix_consolidate" for c in attempts[0]["calls"]) == (
        mode in ("invalid", "compact")
    )


def test_sar_notes_only_never_become_a_delivery(site, monkeypatch):
    from packages.loop_core import runner

    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site

    def reply(model, system, user):
        if model == "target":
            assert "locked_test" not in user
            assert ("APPENDIX_START" in system) == user.startswith("train-")
            return "001"
        assert "validation-" not in user and "locked_test" not in user
        return json.dumps({"appendix_notes": ["Keep padding."], "patch": {"edits": []}})

    models.respond = reply
    _, summary, report = execute(payload("skill"))
    search = report["candidate_comparison"]["search"]
    initial, last = search["appendix"]
    assert initial["version_id"] != last["version_id"]
    assert search["upstream"]["best_version_id"] == initial["parent_version_id"]
    assert summary["recommendation"] == "keep_baseline"
    assert "仅更新工作稿附录" in search["attempts"][0]["gap"]


def test_native_context_only_includes_explicit_goal_and_locks(site):
    _, _, models, execute = site
    models.combine = True
    permission = "只做建议，不改变原记录。"
    contract = "仅返回 JSON 对象，恰含编号一个键。"
    body = payload("skill", protected_text=[permission])
    body["prompt_content"] = f"{OLD}\nKeep the prefix.\n## 输出格式\n{contract}\n{permission}"
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    calls = trace["attempts"][0]["calls"]
    assert trace["edit_guidance"] == "explicit_only"
    assert [c["exact_pool_matches"] for c in calls if "proposals" in c] == [
        [[1]],
        [[2]],
        [[0], [1], [2]],
    ]
    assert [c["source"] for c in calls if c["stage"] == "analyst"] == ["failure", "success"]
    assert [len(c["proposals"]) for c in calls if c["stage"] in ("analyst", "merge")] == [1, 1, 3]
    for req, call in zip(
        [r for r in models.requests if r["model"] == "optimizer"], calls, strict=True
    ):
        user = req["messages"][1]["content"]
        assert "Development pair " not in user and "editing_guidance" not in user
        if call["stage"] == "analyst":
            context = json.loads(user.split("\n\n", 1)[0])
            assert context == {"protected_fragments": [permission], "goal": "Preserve width"}
        else:
            assert "protected_fragments" not in user
    assert report["recommended_content"] == body["prompt_content"].replace(OLD, NEW).replace(
        "Keep the prefix.", "Preserve width."
    )


@pytest.mark.parametrize("sar", [False, True])
@pytest.mark.parametrize(
    "mode", ["normal", "rejected", "all_correct", "budget", "unsafe", "dev_perfect"]
)
def test_failure_only_site(site, monkeypatch, sar, mode):
    from packages.loop_core import runner

    if sar:
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site
    body = payload("skill", rounds=1 if mode == "normal" else 2, failure_only=True)
    if mode == "rejected":
        models.proposals = ["Return a plain ID.", NEW]
    elif mode == "all_correct":
        body["prompt_content"] = NEW
    elif mode == "dev_perfect":

        def respond(model, system, user):
            assert model == "target"
            return user.split("-")[-1].zfill(3) if user.startswith("train-") else "wrong"

        models.respond = respond
    elif mode == "budget":
        body["optimizer"]["max_optimizer_calls"] = 1
    elif mode == "unsafe":
        body["optimizer"]["protected_text"] = [OLD]
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    assert trace["failure_only"] is True
    assert trace["selection"] == "skillopt.evaluate_gate:hard"
    requests = [r["messages"][1]["content"] for r in models.requests if r["model"] == "optimizer"]
    assert not any(
        "Successful Trajectories" in u or "locked_test-" in u or "validation-" in u
        for u in requests
    )
    assert report["resource_consumption"]["optimizer_calls"] == len(requests)
    assert all(
        len(b["case_ids"]) == (4 if b["partition"] == "train" else 3) for b in trace["batches"]
    )
    if mode in ("all_correct", "dev_perfect"):
        assert not requests
        assert report["stop_reason_detail"] == "no_supported_prompt_change"
        assert trace["upstream"]["steps"] == 2
        assert "locked_test-" not in str(models.requests)
        return
    assert "Failed Trajectories (3 total)" in requests[0]
    assert "Development pair " not in requests[0]
    if mode in ("budget", "unsafe"):
        assert trace["attempts"][0]["decision"] == (
            "budget_exhausted" if mode == "budget" else "unsafe_edit"
        )
        assert "locked_test-" not in str(models.requests)
        return
    assert trace["upstream"]["accepted"] == 1
    assert trace["proposal_summary"]["failure_pool"] == 1 + int(mode == "rejected")
    assert trace["proposal_summary"]["accepted"] == 1
    assert trace["upstream"]["rejected"] == int(mode == "rejected")
    assert trace["attempts"][int(mode == "rejected")]["parent_candidate_id"] is None
    assert report["recommended_content"].strip().startswith("# ID formatting\n\n" + NEW)


def test_failure_only_is_strict_and_specific_to_skillopt(site):
    client, _, _, _ = site
    for engine, flag in [("legacy", True), ("gepa", True), ("skillopt", "false")]:
        body = payload()
        body["optimizer"] = {"engine": engine, "failure_only": flag}
        assert client.post("/api/optimization/run", json=body).status_code == 422
