"""Regression checks for the search-only local claims trial. No external inference."""

import json

import httpx
import pytest

from packages.benchmark import skillopt_claims as trial
from packages.benchmark.materials import canonical, digest, load


def test_partition_and_frozen_policy():
    plan = trial.protocol()
    assert digest(plan) == "ef9356f17c835239d67bb282a3a49e60e33d2997eea73d06213f1b3387a9db02"
    assert not plan["acceptance"]
    assert len(plan["cases"]) == 24
    assert len({r["family"] for r in plan["cases"]}) == 18
    assert all(part in plan["seed"] for part in plan["protected"])
    assert all(
        r["partition"] == ("train" if i < 12 else "validation") for i, r in enumerate(plan["cases"])
    )
    paired = trial.protocol(paired=True)
    assert digest(paired) == "9226bb92de7b8ca2669e138acebf3ac66eacf3e5e1bcb4237f9ab2dd512a9e09"
    assert {k: paired[k] for k in plan} == plan


def test_local_schema_constrains_only_visible_evidence():
    message = '{"previous_rejection":null}\nDevelopment pair ' + json.dumps(
        {"failure": "D3", "control": "D7", "wrong_fields": ["alpha", "beta"]}
    )
    data = trial.analyst_schema(message)["properties"]["patch"]["properties"]["edits"]
    assert data["maxItems"] == 2 and not data.get("minItems")
    edit = data["items"]["properties"]
    assert edit["target"] == edit["content"] == {"type": "string"}
    [diagnosis] = edit["diagnosis"]["anyOf"]
    assert diagnosis["properties"]["failure"] == {"const": "D3"}
    assert diagnosis["properties"]["control"] == {"const": "D7"}
    assert diagnosis["properties"]["field"] == {"enum": ["alpha", "beta"]}


def test_original_misquoted_evidence_stopped_before_evaluation():
    record = load(trial.ARCHIVE)
    assert digest(record) == trial.FIRST_DIGEST
    [attempt] = record["result"]["trace"]["attempts"]
    assert attempt["decision"] == "unsafe_edit" and "配对" in attempt["gap"]
    assert record["result"]["selected"] is None and not record["result"]["versions"]
    assert len(record["receipts"]) == 28
    assert record["rounds"][0]["retained"] == {"train": 5, "validation": 7}
    assert record["rounds"][1]["usage"] == {
        "calls": 4,
        "input": 9632,
        "output": 2666,
        "ms": 613912,
    }
    with pytest.raises(ValueError, match="Original answers changed"):
        trial.Audit(trial.protocol(paired=True), replay=record["receipts"][1:])


def test_second_round_repeated_the_vetoed_text_without_another_rollout():
    record = load(trial.PAIRED_ARCHIVE)
    assert digest(record) == "e48fbf750b244575f2664be7173457fc963112a3daaa3de84e904c7029812169"
    original = load(trial.ARCHIVE)
    assert record["receipts"][:24] == original["receipts"][:24]
    calls = original["receipts"] + record["receipts"][24:]
    assert len(calls) == 60
    assert sum(row["input"] + row["output"] for row in calls) == 54662
    assert sum(row["elapsed_ms"] for row in calls) == 2052167

    baseline, first, second = record["rounds"]
    assert first["candidate"] == {"train": 10, "validation": 9}
    assert first["versus_original"]["validation"] == {
        "fixed": ["V1", "V4", "V9"],
        "regressed": ["V12"],
    }
    assert baseline["retained"] == first["retained"] == second["retained"]
    assert second["candidate_id"] is None and second["versus_first_accepted"] is None
    assert second["usage"] == {"calls": 4, "input": 10129, "output": 2300, "ms": 534775}
    assert all(r["role"] == "optimizer" for r in record["receipts"] if r["round"] == 2)

    result = record["result"]
    a, b = result["trace"]["attempts"]
    assert a["upstream_action"] == "accept_new_best" and a["decision"] == "regression"
    assert (
        a["feedback_sent_next"]
        == b["feedback_received"]
        == {"round": 1, "selection": "rejected", "counterexamples": [], "unfixed_development": []}
    )
    assert b["decision"] == "unsafe_edit" and b["gap"] == "未逐项回应上轮开发反例"
    assert any(e["diagnosis"]["addresses"] for e in b["edits"])
    assert result["selected"] is None and result["stop"] == "no_supported_prompt_change"
    rejected = trial.ARCHIVE.with_name("skillopt-claims-rejected.txt").read_text(encoding="utf-8")
    for step in (a, b):
        assert step["parent_candidate_id"] is None
        text = record["plan"]["seed"]
        for edit in step["edits"]:
            assert edit["op"] == "replace" and text.count(edit["target"]) == 1
            text = text.replace(edit["target"], edit["content"], 1)
        assert text == rejected == result["versions"]["1"]


def test_discarded_candidate_counts_as_cost_but_not_improvement():
    # Independent from any outcome of the actual model run.
    cases = [{"id": x} for x in ("D1", "D2", "V1", "V2")]
    batches = []
    for ident, scores in [(None, [0, 0]), (1, [1, 0]), (2, [0, 1]), (3, [1, 1])]:
        for split, ids in [("train", [1, 2]), ("validation", [3, 4])]:
            batches.append(
                {"candidate_id": ident, "case_ids": ids, "scores": scores, "partition": split}
            )
    attempts = [
        {
            "round": r,
            "candidate_id": r,
            "parent_candidate_id": None if r == 1 else 1,
            "decision": "regression" if r == 2 else "accepted",
        }
        for r in (1, 2, 3)
    ]
    receipts = [{"round": 2, "input": 50, "output": 2, "elapsed_ms": 1000}]
    rows = trial.compare(
        {"cases": cases},
        {"selected": 3, "trace": {"batches": batches, "attempts": attempts}},
        receipts,
    )
    assert rows[2]["usage"]["input"] == 50
    assert rows[2]["versus_parent"]["validation"] == {"fixed": ["V2"], "regressed": ["V1"]}
    assert rows[2]["retained_id"] == 1
    assert rows[2]["versus_first_accepted"]["validation"]["fixed"] == []
    assert rows[3]["versus_first_accepted"]["validation"]["fixed"] == ["V2"]


@pytest.mark.asyncio
async def test_claims_dry_run_stops_on_abstention(tmp_path, monkeypatch):
    pytest.importorskip("skillopt")
    plan = trial.protocol()
    answers = {r["question"]: r["expected_answer"] for r in plan["cases"]}
    answers[plan["cases"][0]["question"]] = plan["cases"][1]["expected_answer"]
    calls = []

    async def simulated(self, request):
        assert request.url.host == "127.0.0.1"
        task = json.loads(request.content)["messages"][1]["content"]
        if task not in answers:
            assert not any(r["question"] in task for r in plan["cases"][12:])
        calls.append(task)
        content = answers.get(task, '{"patch":{"reasoning":"inconclusive","edits":[]}}')
        return httpx.Response(
            200,
            request=request,
            json={
                "model": trial.MODEL,
                "usage": {"prompt_tokens": 19, "completion_tokens": 8},
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", simulated)
    run = await trial.conduct(plan, directory=tmp_path)
    assert run["result"]["selected"] is None
    assert run["rounds"][0]["usage"]["calls"] == 24
    assert run["rounds"][1]["decision"] == "skip_no_patches"
    assert await trial.review(run) == run["rounds"]
    assert len(calls) == len(run["receipts"])


@pytest.mark.asyncio
@pytest.mark.parametrize("archive", [trial.ARCHIVE, trial.PAIRED_ARCHIVE])
async def test_recorded_local_search_without_model(monkeypatch, archive):
    pytest.importorskip("skillopt")
    record = load(archive)

    async def offline(*args, **kwargs):
        pytest.fail("replay attempted a real model call")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    assert await trial.review(record) == record["rounds"]


@pytest.mark.parametrize("archive", [trial.ARCHIVE, trial.PAIRED_ARCHIVE])
def test_independently_score_all_raw_claims_answers(archive):
    record = load(archive)
    plan, trace = record["plan"], record["result"]["trace"]
    assert plan == trial.protocol(paired=archive == trial.PAIRED_ARCHIVE)
    targets = [r for r in record["receipts"] if r["role"] == "target"]
    assert sum(r["usage"]["calls"] for r in record["rounds"]) == len(record["receipts"])
    assert sum(r["usage"]["input"] + r["usage"]["output"] for r in record["rounds"]) == sum(
        r["input"] + r["output"] for r in record["receipts"]
    )
    scored, used = {}, []
    for batch in trace["batches"]:
        scores = scored.setdefault(batch["candidate_id"], {})
        for idx, eid, score in zip(
            batch["case_ids"], batch["execution_ids"], batch["scores"], strict=True
        ):
            entry, receipt = plan["cases"][idx - 1], targets[eid - 1]
            assert entry["partition"] == batch["partition"]
            assert receipt["case"] == entry["id"] and receipt["finish"] == "stop"
            assert idx not in scores
            used.append(eid)
            expected, actual = json.loads(entry["expected_answer"]), json.loads(receipt["content"])
            assert (canonical(actual) == canonical(expected)) == bool(score)
            scores[idx] = {
                k
                for k in expected
                if k in actual and canonical(expected[k]) == canonical(actual[k])
            }
    assert sorted(used) == list(range(1, len(targets) + 1))
    retained = None
    for step in trace["attempts"]:
        assert step["parent_candidate_id"] == retained
        if step["decision"] == "accepted":
            candidate = step["candidate_id"]
            assert len(scored[candidate]) == len(scored[retained]) == 24
            for idx, good in scored[retained].items():
                assert good <= scored[candidate][idx]
            assert step["validation"]["fixed"] and not step["validation"]["regressed"]
            retained = candidate
    assert record["result"]["selected"] == retained
    for version in record["result"]["versions"].values():
        assert all(fragment in version for fragment in plan["protected"])
        assert version.partition("## 输出格式")[2] == plan["seed"].partition("## 输出格式")[2]
