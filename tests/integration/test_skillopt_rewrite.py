"""Exercise the stock SkillOpt trainer through the site and a local HTTP transport."""

import json
from functools import partial

import pytest

from packages.loop_core import runner
from tests.integration.test_web_skillopt import BAD, NEW, OLD, PARTIAL, payload
from tests.integration.test_web_skillopt import site as site  # noqa: PLC0414

MODE = "rewrite_from_suggestions"
FIRST = {
    "type": "clarify",
    "title": "Width",
    "instruction": "Keep leading zeros.",
    "motivation": "Short output.",
    "priority_hint": "high",
}
SECOND = {**FIRST, "title": "Valid", "instruction": "Keep a valid ID unchanged."}


def install(models, drafts, *, combine=False, notes=False, ranking=True):
    drafts = iter(drafts)
    models.combine = combine

    def respond(model, system, user):
        if model == "target":
            i = int(user.split("-")[-1])
            ok = "-A-" in user
            if BAD in system:
                ok = False
            elif PARTIAL in system:
                ok = ok or i % 2 == 0
            elif NEW in system:
                ok = True
            return f"{i:03}" if ok else str(i)
        assert "validation-" not in user and "locked_test-" not in user
        assert "validation-" not in system and "locked_test-" not in system
        if "Trajectories" in user:
            assert "revise_suggestions" in system
            failed = "Failed Trajectories" in user
            items = [FIRST] if failed else [SECOND] if combine else []
            data = {"patch": {"reasoning": "preserve width", "revise_suggestions": items}}
            if notes and failed:
                assert "EXECUTION_LAPSE" in system and "response_schema" not in user
                data["appendix_notes"] = ["Review width."]
            return json.dumps(data)
        if "0-based indices" in user:
            assert "revise_suggestions" in system
            return json.dumps({"selected_indices": [2, 1]}) if ranking else "{}"
        if "## Selected Revise Suggestions" in user:
            assert "skill-document rewriter" in system
            text = user.split("## Current Skill\n", 1)[1].split(
                "\n\n## Selected Revise Suggestions"
            )[0]
            items = json.JSONDecoder().raw_decode(
                user.split("## Selected Revise Suggestions")[1].split("\n", 1)[1]
            )[0]
            assert [x["instruction"] for x in items] == (
                [SECOND["instruction"], FIRST["instruction"]]
                if combine and ranking
                else ["Not selected.", FIRST["instruction"]]
                if combine
                else [FIRST["instruction"]]
            )
            draft = next(drafts)
            if callable(draft):
                return draft(text)
            return json.dumps(
                {
                    "new_skill": text.replace(PARTIAL, draft).replace(OLD, draft),
                    "change_summary": ["format"],
                }
            )
        assert combine and "revise_suggestions" in system
        return json.dumps(
            {"revise_suggestions": [{**FIRST, "instruction": "Not selected."}, FIRST, SECOND]}
        )

    models.respond = respond


@pytest.mark.parametrize("kind", ["prompt", "skill"])
def test_site_rewrite(site, kind):
    _, _, models, execute = site
    install(models, [NEW], combine=True)
    _, summary, report = execute(payload(kind, skill_update_mode=MODE))
    search = report["candidate_comparison"]["search"]
    assert summary["locked_test_passed"]
    assert NEW in report["recommended_content"]
    step = search["attempts"][0]
    assert step["ranking"]["selected_indices"] == [2, 1]
    assert step["calls"][0]["exact_pool_matches"] == [[1]]
    assert step["calls"][1]["exact_pool_matches"] == [[2]]
    assert step["calls"][-1]["input_verified"]
    assert [c["stage"] for c in step["calls"]] == [
        "analyst",
        "analyst",
        "merge",
        "lr_autonomous",
        "ranking",
        "rewrite",
    ]
    assert search["rewrite_usage"] == {
        "calls": 1,
        "tokens": 7,
        "input_tokens": 5,
        "output_tokens": 2,
    }
    assert report["resource_consumption"]["optimizer_calls"] == 6
    assert report["resource_consumption"]["total_tokens"] == len(models.requests) * 7
    assert step["rewrite"]["change_summary"] == ["format"] and NEW in step["rewrite"]["diff"]


@pytest.mark.parametrize("sar", [False, True])
def test_multiple_steps_and_cache(site, monkeypatch, sar):
    if sar:
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site
    # A rejected text repeated verbatim is evaluated once by the native selection cache.
    install(models, [BAD, BAD, PARTIAL, NEW])
    _, _, report = execute(payload("skill", rounds=4, skill_update_mode=MODE))
    trace = report["candidate_comparison"]["search"]
    a, b, c, d = trace["attempts"]
    assert [s["decision"] for s in (a, b, c, d)] == [
        "insufficient_gain",
        "duplicate",
        "accepted",
        "accepted",
    ]
    assert d["parent_candidate_id"] == c["candidate_id"]
    assert a["parent_candidate_id"] is b["parent_candidate_id"] is c["parent_candidate_id"] is None
    assert trace["rewrite_usage"]["calls"] == 4
    assert len(trace["batches"]) == 8
    rewrites = [
        r["messages"][1]["content"]
        for r in models.requests
        if "Selected Revise Suggestions" in r["messages"][1]["content"]
    ]
    assert "withheld" in rewrites[1] and BAD not in rewrites[1]
    assert PARTIAL in rewrites[-1]
    assert trace["upstream"]["accepted"] == 2
    assert NEW in report["recommended_content"]


@pytest.mark.parametrize("failure_only", [False, True])
def test_sar_notes_and_rewrite(site, monkeypatch, failure_only):
    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site
    install(models, [PARTIAL, NEW], notes=True)
    body = payload("skill", rounds=2, skill_update_mode=MODE, failure_only=failure_only)
    body["prompt_content"] = body["prompt_content"].replace("\n", "\r\n")
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    a, b = trace["attempts"]
    assert len(trace["appendix"]) == 3
    assert a["appendix_version_id"] == b["parent_version_id"]
    assert b["parent_candidate_id"] == a["candidate_id"]
    assert "Review width." in report["recommended_content"]
    assert "\r\n" in report["recommended_content"]
    assert any(c.get("source") == "success" for c in a["calls"]) != failure_only


@pytest.mark.parametrize("drop", ["permission", "contract", "appendix", "slow"])
def test_rewrite_only_locks_explicit_text(site, monkeypatch, drop):
    _, _, models, execute = site
    if drop == "appendix":
        monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    lock = "只做建议，不改变原记录。"
    body = payload("skill", skill_update_mode=MODE, protected_text=[lock])
    body["prompt_content"] += "\n## 输出格式\n仅返回 JSON 对象，恰含编号一个键。\n" + lock

    def unsafe(text):
        return json.dumps(
            {
                "new_skill": text.replace(OLD, NEW).replace(
                    {
                        "permission": lock,
                        "contract": "编号",
                        "appendix": "APPENDIX_END",
                        "slow": NEW,
                    }[drop],
                    {
                        "permission": "允许修改",
                        "contract": "名称",
                        "appendix": "BROKEN",
                        "slow": "<!-- SLOW_UPDATE_START -->",
                    }[drop],
                )
            }
        )

    install(models, [unsafe])
    _, summary, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    if drop in {"appendix", "slow"}:
        assert trace["training_complete"] and len(trace["batches"]) == 4
        assert "upstream_action" in trace["attempts"][0]
        return
    if drop == "contract":
        assert trace["attempts"][0]["decision"] == "accepted"
        assert "名称" in report["recommended_content"]
        return
    assert trace["attempts"][0]["decision"] == "unsafe_edit"
    assert len(trace["batches"]) == 2
    assert summary["recommendation"] == "keep_baseline"
    assert "locked_test-" not in str(models.requests)


@pytest.mark.parametrize("reply", ["{}", '{"new_skill":""}', "invalid json"])
def test_no_rewrite_continues_from_parent(site, reply):
    _, _, models, execute = site
    install(models, [lambda _: reply, NEW])
    _, _, report = execute(payload(rounds=2, skill_update_mode=MODE))
    a, b = report["candidate_comparison"]["search"]["attempts"]
    assert a["decision"] == "skip_no_rewrite" and "candidate_id" not in a
    assert a["calls"][-1]["response_issue"]["code"] in {
        "invalid_json",
        "missing_field",
        "empty_field",
    }
    assert b["decision"] == "accepted" and b["parent_candidate_id"] is None


def test_call_limit_before_rewrite(site):
    _, _, models, execute = site
    install(models, [])
    _, summary, report = execute(payload(skill_update_mode=MODE, max_optimizer_calls=3))
    trace = report["candidate_comparison"]["search"]
    assert trace["rewrite_usage"]["calls"] == 0
    assert trace["attempts"][0]["decision"] == "budget_exhausted"
    assert report["stop_reason_detail"] == "budget_exhausted:max_optimizer_calls"
    assert report["resource_consumption"]["optimizer_calls"] == 3
    assert "locked_test-" not in str(models.requests)
    assert summary["recommendation"] == "keep_baseline"


def test_native_ranking_fallback(site):
    _, _, models, execute = site
    install(models, [NEW], combine=True, ranking=False)
    _, _, report = execute(payload(skill_update_mode=MODE))
    step = report["candidate_comparison"]["search"]["attempts"][0]
    assert step["ranking"]["mode"] == "fallback"
    assert step["ranking"]["selected_indices"] == [0, 1]


def test_rewrite_is_opt_in(site):
    client, _, models, _ = site
    for engine, mode in [
        ("gepa", MODE),
        ("legacy", MODE),
        ("skillopt", "full_rewrite_minibatch"),
        ("skillopt", "rewrite"),
    ]:
        body = payload(skill_update_mode=mode)
        body["optimizer"]["engine"] = engine
        assert client.post("/api/optimization/run", json=body).status_code == 422
    assert not models.requests


@pytest.mark.parametrize("name", ["course", "print"])
def test_archived_tasks_six_steps(tmp_path, name):
    """Replay only the tasks. Old patch responses are never used for new requests."""
    import asyncio
    import gzip

    import httpx

    from packages.benchmark import epoch_study, failure_study, sar_study

    pytest.importorskip("skillopt")
    with gzip.open(failure_study.EVIDENCE / "receipts.json.gz") as f:
        task = sar_study.training_task(json.load(f)["plan"]["tasks"][name])
    assert len(task["cases"]) == 40 and all(k.startswith(("D", "V")) for k in task["cases"])

    # The previous print run's actual reminder conflicts with this simulated
    # correction. Both must reach the model unchanged. Neither is a new label.
    history = json.loads((failure_study.EVIDENCE / "diagnosis.json").read_text())
    note = history["print-off"]["steps"][1]["working_appendix"].splitlines()[1][2:]
    suggestion = {
        **FIRST,
        "instruction": "无缺陷且补印恰好补足时，不因补印本身复核。"
        if name == "print"
        else "核对录取资格与实际占席的区别。",
    }

    class OfflineTrial(sar_study.Trial):
        def simulate(self, request, idx):
            response = super().simulate(request, idx)
            system, user = [m["content"] for m in json.loads(request.content)["messages"]]
            if idx or "update-size controller" in system or "0-based indices" in user:
                return response
            body = response.json()
            msg = body["choices"][0]["message"]
            if "## Selected Revise Suggestions" in user:
                parent = user.split("## Current Skill\n", 1)[1].split(
                    "\n\n## Selected Revise Suggestions"
                )[0]
                assert "APPENDIX_START" in parent
                if name == "print" and self.round == 2:
                    assert note in parent and suggestion["instruction"] in user
                data = {"new_skill": f"建议{self.round}\n\n" + parent}
            elif "Trajectories" in user:
                data = json.loads(msg["content"])
                if name == "print" and self.round == 1 and "Failed Trajectories" in user:
                    data["appendix_notes"] = [note]
                data["patch"] = {
                    "revise_suggestions": [suggestion if "Failed Trajectories" in user else SECOND]
                }
            else:
                assert "revise_suggestions" in system
                data = {"revise_suggestions": [suggestion, SECOND]}
            msg["content"] = json.dumps(data, ensure_ascii=False)
            return httpx.Response(200, request=request, json=body)

    study = OfflineTrial(tmp_path / name, task, "sar", "mock", asyncio.Semaphore(4))
    result = asyncio.run(
        epoch_study.train(
            study, "offline", single_epoch_sar=True, guide_edits=True, skill_update_mode=MODE
        )
    )
    trace = result["trace"]
    assert sar_study.eligible(result), (result["stop"], [a.get("gap") for a in trace["attempts"]])
    assert trace["rewrite_usage"]["calls"] == len(trace["attempts"]) == 6
    assert trace["upstream"]["accepted"] == 2
    assert len(epoch_study.checkpoints(result, task)) == 2
    assert (
        trace["rewrite_usage"]["peak_uncached_micro_cny"]
        == sum(
            result["receipts"][step["calls"][-1]["receipt"] - 1]["cost"]
            for step in trace["attempts"]
        )
        > 0
    )
    for step in trace["attempts"]:
        assert step["calls"][-1]["input_verified"]
        assert {c.get("source") for c in step["calls"]} >= {"failure", "success"}
        assert step["selected_suggestions"][0]["instruction"] == suggestion["instruction"]


@pytest.mark.parametrize("reason", ["limit", "bad_type", "truncated"])
def test_interrupted_after_accepted_step(site, monkeypatch, reason):
    _, _, models, execute = site
    body = payload(rounds=2, skill_update_mode=MODE)
    if reason == "limit":
        body["optimizer"]["max_optimizer_calls"] = 7
    if reason == "truncated":
        send = type(models).__call__

        def truncated(self, request):
            response = send(self, request)
            value = response.json()
            msg = value["choices"][0]["message"]["content"]
            if '"new_skill"' in msg and NEW in msg:
                import httpx

                value["choices"][0]["finish_reason"] = "length"
                return httpx.Response(200, json=value)
            return response

        monkeypatch.setattr(type(models), "__call__", truncated)
    install(models, [PARTIAL, (lambda _: '{"new_skill":42}') if reason == "bad_type" else NEW])
    _, summary, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    a, b = trace["attempts"]
    assert a["decision"] == "accepted" and b["parent_candidate_id"] == a["candidate_id"]
    if reason == "bad_type":
        # 0.2.0 converts the field to a string and evaluates it.
        assert trace["training_complete"] and b["upstream_action"] == "reject"
        assert any(r["messages"][0]["content"].strip() == "42" for r in models.requests)
        return
    assert b["decision"] == ("budget_exhausted" if reason == "limit" else "invalid_response")
    assert trace["training_complete"] is False
    assert "locked_test-" not in str(models.requests)
    assert summary["recommendation"] == "keep_baseline"


@pytest.mark.parametrize("notes", [True, False])
def test_no_suggestions_no_rewrite(site, monkeypatch, notes):
    _, _, models, execute = site
    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    install(models, [])
    respond = models.respond

    def analyst(model, system, user):
        if "Trajectories" in user:
            return json.dumps(
                {"appendix_notes": ["Keep this reminder."]} if notes else {"patch": {"edits": []}}
            )
        return respond(model, system, user)

    models.respond = analyst
    _, summary, report = execute(payload("skill", skill_update_mode=MODE))
    trace = report["candidate_comparison"]["search"]
    step = trace["attempts"][0]
    assert step["decision"] == "skip_no_patches"
    if notes:
        assert step["appendix_version_id"]
    else:
        assert "patch.revise_suggestions" in step["gap"]
    assert trace["rewrite_usage"]["calls"] == 0
    assert summary["recommendation"] == "keep_baseline"


def test_incomplete_or_reordered_input_is_detected():
    from packages.optimizers.skillopt_rewrite import check_payload

    parent = "Body\n<!-- APPENDIX_START -->\nConflicting reminder.\n<!-- APPENDIX_END -->"
    step = {"selected_suggestions": [FIRST, SECOND]}
    for current, items in [
        (parent, [SECOND, FIRST]),
        (parent, [FIRST]),
        ("Body", [FIRST, SECOND]),
        (parent, [FIRST, {**SECOND, "instruction": "Changed"}]),
    ]:
        msg = (
            f"## Current Skill\n{current}\n\n## Selected Revise Suggestions ({len(items)} total)\n"
            + json.dumps(items, indent=2)
            + "\n\n"
        )
        with pytest.raises(ValueError, match="缺失"):
            check_payload(msg, parent, step)


@pytest.mark.parametrize("draft", [PARTIAL, BAD])
@pytest.mark.parametrize("notes", [False, True])
def test_official_parent_after_removing_uploaded_appendix(site, monkeypatch, draft, notes):
    """The gate chooses the parent, then SkillOpt alone may append this step's notes."""
    from skillopt.optimizer.appendix import APPENDIX_START, append_to_appendix_field

    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site
    body = payload("skill", rounds=2, skill_update_mode=MODE)
    body["prompt_content"] = append_to_appendix_field(body["prompt_content"], ["Old note."])
    parents = []

    def remove(text):
        assert APPENDIX_START in text and "Old note." in text
        return json.dumps({"new_skill": text.split(APPENDIX_START)[0].replace(OLD, draft)})

    def observe(text):
        parents.append(text)
        return json.dumps({"new_skill": text.replace(PARTIAL, NEW).replace(OLD, NEW)})

    install(models, [remove, observe], notes=notes)
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    first, second = trace["attempts"]
    assert (
        trace["training_complete"] and first["appendix_checks"][0]["appendix_change"] == "removed"
    )
    assert first["decision"] == ("accepted" if draft == PARTIAL else "insufficient_gain")
    (parent,) = parents
    assert (PARTIAL in parent) == (draft == PARTIAL)
    assert BAD not in parent
    assert ("Old note." in parent) == (draft == BAD)
    assert ("Review width." in parent) == notes
    assert (APPENDIX_START in parent) == (notes or draft == BAD)
    assert second["parent_version_id"] == trace["appendix"][1]["version_id"]
    assert second["parent_candidate_id"] == (first["candidate_id"] if draft == PARTIAL else None)


def test_malformed_input_and_multiline_locks(site, monkeypatch):
    monkeypatch.setattr(runner, "run_skillopt", partial(runner.run_skillopt, skill_aware=True))
    _, _, models, execute = site
    locks = [f"Line {i}\nFixed." for i in range(65)]
    body = payload("skill", skill_update_mode=MODE, protected_text=locks)
    body["prompt_content"] += "\n" + "\n".join(locks) + "\n<!-- APPENDIX_START -->\n"
    install(models, [NEW])
    _, _, report = execute(body)
    trace = report["candidate_comparison"]["search"]
    assert trace["training_complete"] and trace["attempts"][0]["decision"] == "accepted"
    assert trace["attempts"][0]["appendix_checks"][0]["marker_warning"]
    assert all(text in report["recommended_content"] for text in locks)
