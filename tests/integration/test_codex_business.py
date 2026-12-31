"""Local CLI double and the actual web worker process one procurement packet."""

import asyncio
import hashlib
import json
import subprocess
from collections import Counter

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.api.app.api.routes import optimization
from apps.api.app.iteration_offline import request_body
from apps.worker import evaluations as worker
from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import Bundle, encode
from packages.loop_core.runner import LoopRunner
from scripts.codex_development import PREFIX
from tests.integration import test_evaluation_iteration as web
from tests.integration.test_evaluation_auto import APIS, AUTO, LIVE
from tests.integration.test_evaluation_auto import fake as fake  # noqa: PLC0414
from tests.integration.test_evaluation_auto import site as site  # noqa: PLC0414

TITLE = "采购合同变更审核"
LINES = [
    "按变更额度审核。",
    "超限需复签。",
    "加急豁免复签。",
    "撤销优先，超限均须复签。",
    "先驳回撤销单，超限且无加急授权时复签，其余放行。",
]
# A, B and C follow the requested trajectory. D and E give the *real* GEPA
# acceptance test a net improvement at steps 2 and 3, even after losing B/A.
CORRECT = ["bf", "abf", "acdf", "bcdef", "abcdef"]
BODY = TITLE + "\n" + LINES[0] + "\n\n<!-- SLOW_UPDATE_START -->\n<!-- SLOW_UPDATE_END -->"
USAGE = {"input_tokens": 5, "cached_input_tokens": 0, "output_tokens": 2}


def procurement(root):
    root.mkdir()
    (root / "config.yaml").write_text(
        "version: 1\nbusiness: contracts\nmodel: codex-subscription\nrepeats: 1\ngrader: json\n"
    )
    (root / "SKILL.md").write_text(f"---\nname: amend\ndescription: {TITLE}\n---\n{BODY}\n")
    families, rows = {}, []
    for j, (prefix, partition) in enumerate(
        [("d", "train"), ("v", "validation"), ("t", "locked_test")]
    ):
        for k, label in enumerate("abcdef"):
            family = f"{prefix}-vendor-{k // 2}"
            families[family] = partition
            cancelled, urgent = label in "be", label in "ce"
            amount = [105, 120, 130, 100, 145, 70][k] + j
            limit = 100 + j
            rows.append(
                {
                    "id": prefix + label,
                    "family": family,
                    "prompt": f"核对合同 {prefix}{label}，返回签批、归档和凭据。",
                    "input": {"撤销": cancelled, "加急授权": urgent, "变更": amount, "限额": limit},
                    "expected": {
                        "签批": not cancelled and amount > limit and not urgent,
                        "归档": "驳回" if cancelled else "变更",
                        "凭据": f"{partition}-local-{k}",
                    },
                    "should_trigger": True,
                }
            )
    (root / "dataset.jsonl").write_text("".join(encode(r) + "\n" for r in rows))
    spec = {
        "goal": "核对采购变更是否需要复签及归档状态",
        "critical": ["签批"],
        "seed": 0,
        "rounds": 4,
        "families": families,
        "target_limit": 240,
        "edit_limit": 64,
        "acceptance_limit": 240,
        "acceptance_repeats": 1,
        "session_limit": 1500,
    }
    (root / "iteration.json").write_text(encode(spec))
    return Bundle(root), spec


def answer(prompt):
    """Only a CLI string enters this double. No answer key or business packet."""
    version = next(i for i, line in enumerate(LINES) if line in prompt.splitlines())
    uid = prompt.split("核对合同 ", 1)[1][:2]
    data = json.loads(prompt[prompt.index("{") : prompt.rindex("}") + 1])
    approve = not (data["撤销"] or data["加急授权"]) and data["变更"] > data["限额"]
    partition = {"d": "train", "v": "validation", "t": "locked_test"}[uid[0]]
    return encode(
        {
            "签批": approve if uid[1] in CORRECT[version] else not approve,
            "归档": "驳回" if data["撤销"] else "变更",
            "凭据": f"{partition}-local-{'abcdef'.index(uid[1])}",
        }
    )


def propose(step, stage, prompt):
    if stage in ("slow_update", "meta_skill"):
        return encode({stage + "_content": f"保留第{step}次签批检查"})
    old, new = LINES[step - 1 : step + 1]
    draft = BODY.replace(LINES[0], new)
    if stage == "direct":
        return encode({"reasoning": "开发复核", "prompt": draft})
    if stage == "gepa":
        return "```\n" + draft + "\n```"
    patch = {"edits": [{"op": "replace", "target": old, "content": new}]}
    if stage == "analyst":
        # Give both analysts a proposal to exercise the actual final Merge.
        tag = "成功建议" if "Successful Trajectories" in prompt else "失败建议"
        return encode({"patch": {**patch, "reasoning": tag}})
    if stage == "merge":
        return encode(patch)
    if stage == "ranking":
        return encode({"selected_indices": [0]})
    pytest.fail(f"unexpected editor stage {stage}")


def render(messages):
    if isinstance(messages, str):
        return PREFIX + messages
    return PREFIX + "\n".join(m if isinstance(m, str) else m["content"] for m in messages)


@pytest.fixture(scope="module")
def campaign(tmp_path_factory):
    return run_packet(tmp_path_factory.mktemp("contracts"))


def run_packet(root, vary=None):
    from scripts import codex_iteration

    pack, out = root / "packet", root / "run"
    bundle, spec = procurement(pack)
    actual = []

    def invoke(ticket, prompt):
        assert prompt.startswith(PREFIX)
        assert not any(s in prompt for s in ("validation-local", "locked_test-local"))
        if ticket["stage"] in ("development", "validation", "locked_test"):
            assert f"核对合同 {ticket['case']}，" in prompt
            assert "train-local" not in prompt
            response = answer(prompt)
        else:
            assert "核对合同 v" not in prompt and "核对合同 t" not in prompt
            response = propose(ticket["round"], ticket["stage"], prompt)
        if vary:
            response = vary(ticket, prompt, response)
        actual.append((ticket, prompt, response))
        return f"thread-{ticket['n']}", USAGE.copy(), response

    with pytest.MonkeyPatch.context() as patch:
        import socket

        patch.setattr(socket.socket, "connect", lambda *_: pytest.fail("unexpected network"))
        patch.setattr(subprocess, "Popen", web.isolated)
        preview = asyncio.run(codex_iteration.run(pack, invoke=invoke))
        assert not actual
        report = asyncio.run(codex_iteration.run(pack, out, preview["seal"], invoke=invoke))
    assert report["mode"] == "codex_fixture"
    assert report["external_calls"] == 0
    return bundle, spec, json.loads((out / "training.json").read_text()), report, actual


def check_edits(run, target, calls):
    observed = Counter(
        (t["stage"], t["round"], t["body_sha"], prompt, response)
        for t, prompt, response in calls
        if t["target"] == target
        and t["engine"] == run["engine"]
        and t["stage"] not in ("development", "validation")
    )
    expected = Counter()
    for e in [*run["edits"], *run["native"].get("cross", [])]:
        if "messages" not in e:
            continue
        stage = e.get("stage", e.get("phase"))
        step = e.get("round", e.get("step"))
        if stage not in ("slow_update", "meta_skill"):
            parent = run["steps"][step - 1]["parent"]
            assert e["parent_sha"] == fingerprint(run["versions"][str(parent)])
        expected[stage, step, e["parent_sha"], render(e["messages"]), e["response"]] += 1
    assert expected and observed == expected


def test_actual_session_ledger(campaign):
    bundle, spec, frozen, report, calls = campaign
    versions = {
        fingerprint(body): body
        for lanes in frozen.values()
        for run in lanes.values()
        for body in run["versions"].values()
    }
    sessions = report["sessions"]
    assert sessions["attempts"] == sessions["completed"] == len(calls)
    assert sessions["usage"] == {key: value * len(calls) for key, value in USAGE.items()}
    assert sessions["shared_reuses"] == 3 * 12
    initial = []
    fresh = Counter()
    for n, (t, prompt, _answer) in enumerate(calls, 1):
        assert t["n"] == n
        assert t["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
        uid = t["case"]
        if not uid:
            continue
        request = request_body(bundle, t["target"], versions[t["body_sha"]], uid)
        assert t["request_sha"] == fingerprint(request)
        assert prompt == render(request["messages"])
        partition = spec["families"][bundle.items[uid].family]
        assert t["stage"] == ("development" if partition == "train" else partition)
        if t["fresh"]:
            assert t["engine"] == "skillopt"
            fresh[t["batch"]] += 1
        elif partition != "locked_test" and t["body_sha"] == fingerprint(BODY):
            initial.append(uid)
    assert Counter(initial) == Counter(k for k in bundle.items if k[0] in "dv")
    native = frozen["skill"]["skillopt"]["native"]
    paired = [e["batch"] for e in native["cross"] if e["phase"] in ("rollout_prev", "rollout_curr")]
    assert len(set(paired)) == 6
    assert fresh == {b: 6 for b in [*paired, native["final_validation_batch"]]}


def test_codex_plan_rejects_same_family_across_partitions(tmp_path):
    from scripts import codex_iteration

    pack = tmp_path / "packet"
    procurement(pack)
    for path in (pack / "dataset.jsonl", pack / "iteration.json"):
        path.write_text(path.read_text().replace("t-vendor-1", "D-VENDOR-1"))
    with pytest.raises(ValueError, match="题族不能跨分区"):
        asyncio.run(codex_iteration.run(pack, invoke=lambda *_: pytest.fail("must not send")))


def test_codex_packet(campaign):
    _bundle, _spec, frozen, report, calls = campaign
    assert {key: set(lanes) for key, lanes in frozen.items()} == {
        "prompt": {"direct", "gepa"},
        "skill": {"direct", "skillopt"},
    }
    for target, lanes in frozen.items():
        for name, run in lanes.items():
            assert run["milestones"] == {"original": 0, "first": 1, "second": 2, "final": 4}
            check_edits(run, target, calls)
            progress = [s["development_progress"]["by_case"] for s in run["steps"]]
            for i, step in enumerate(run["steps"]):
                panel = run["batches"][step["development_batch"]]["trials"]
                assert {t["case"] for t in panel if t["passed"]} == {"d" + k for k in CORRECT[i]}
                assert step["decision"] == (
                    "accepted_into_pool" if name == "gepa" else "accept_new_best"
                )
                assert sum(step["validation"].values()) == len(CORRECT[i + 1])
                refs = [
                    p
                    for t, p, _ in calls
                    if t["target"] == target
                    and t["engine"] == name
                    and t["round"] == step["round"]
                    and t["stage"] in ("analyst", "direct", "gepa")
                ]
                for item, n in Counter(map(encode, progress[i].values())).items():
                    assert sum(p.count(item) for p in refs) >= n
            assert progress[1]["da"]["fixed"]
            assert progress[1]["dc"]["consecutive_failures"] == 2
            assert progress[2]["db"]["harmed"]
            assert progress[2]["db"]["critical_losses"] == ["签批"]
            assert progress[3]["da"]["first_repair_relapsed"]
            assert progress[3]["da"]["vs_previous"]["lost_fields"] == ["签批"]
            assert progress[3]["db"]["vs_previous"]["fixed"]
            if name != "skillopt":
                assert run["final_development"]["by_case"]["da"]["recovered_after_relapse"]
            scores = report["targets"][target]["scores"][name]
            assert scores["after_second"] == 2
            assert scores["all_repeats_correct"] == {
                "original": 2,
                "first": 3,
                "second": 4,
                "final": 6,
            }
            assert scores["decision"] == "eligible_for_review"
    assert sum(t["stage"] == "locked_test" for t, _, _ in calls) == report["acceptance_calls"]
    merges = [p for t, p, _ in calls if t["stage"] == "merge"]
    assert len(merges) == 4
    # Native Merge consumes proposals, not the raw development trajectories.
    for p in merges:
        assert "失败建议" in p and "成功建议" in p
        assert "development_progress" not in p and "核对合同 d" not in p
    assert {t["stage"] for t, _, _ in calls} >= {
        "gepa",
        "direct",
        "analyst",
        "merge",
        "slow_update",
        "meta_skill",
    }


def test_detect_corrupt_wire(campaign):
    _, _, frozen, _, calls = campaign
    run = frozen["skill"]["skillopt"]
    for step, case, removed in [
        (2, "Successful", '\ndevelopment_progress {"fixed": true, "gained_fields": ["签批"]}'),
        (2, "Successful", '"fixed": true'),
        (3, "Failed", '"lost_fields": ["签批"]'),
        (4, "Failed", '"first_repair_relapsed": true'),
        (4, "Failed", '"field": "签批"'),
        (4, "Failed", LINES[3]),
    ]:
        i, (ticket, prompt, response) = next(
            (i, call)
            for i, call in enumerate(calls)
            if call[0]["stage"] == "analyst"
            and call[0]["round"] == step
            and case + " Trajectories" in call[1]
        )
        assert removed in prompt
        damaged = list(calls)
        damaged[i] = (ticket, prompt.replace(removed, ""), response)
        with pytest.raises(AssertionError):
            check_edits(run, "skill", damaged)


def test_repeated_draft_rejection_skip_and_retest(tmp_path):
    visits = Counter()

    def vary(t, prompt, response):
        engine, stage = t["engine"], t["stage"]
        visits[engine, stage, prompt] += 1
        first = visits[engine, stage, prompt] == 1
        if engine == "gepa":
            if stage == "gepa" and t["round"] == 2:
                return propose(1, stage, prompt)
            if stage == "validation" and LINES[1] in prompt:
                return response if (t["case"] == "va") == first else "{}"
            if stage == "development" and LINES[3] in prompt:
                return answer(prompt.replace(LINES[3], LINES[4]))
        if engine == "skillopt":
            if stage in ("analyst", "merge"):
                # The first three proposals fail. Patch the retained original rule.
                return response.replace(LINES[t["round"] - 1], LINES[0])
            if stage == "validation" and (not first or any(s in prompt for s in LINES[1:4])):
                return "{}"
        return response

    _, _, frozen, _, calls = run_packet(tmp_path, vary)
    gepa = frozen["prompt"]["gepa"]
    check_edits(gepa, "prompt", calls)
    assert gepa["versions"]["1"] == gepa["versions"]["2"]
    first, again, _, last = gepa["steps"]
    assert first["parent"] == again["parent"] == 0
    assert (first["validation"]["va"], again["validation"]["va"]) == (1, 0)
    assert last["decision"] == "all_scores_perfect" and last["retained"] == 3
    assert len(gepa["edits"]) == 3
    skill = frozen["skill"]["skillopt"]
    check_edits(skill, "skill", calls)
    assert [s["decision"] for s in skill["steps"]] == ["reject"] * 3 + ["accept_new_best"]
    for s in skill["steps"]:
        assert LINES[0] in skill["versions"][str(s["parent"])]
    native = skill["native"]
    assert (
        native["best_origin"] == "step_0004" and native["current_origin"] == "slow_update_epoch_04"
    )
    gate, final = [b for b in skill["batches"] if b.get("origin") == native["current_origin"]]
    assert final["final_validation"] and not gate["final_validation"]
    for before, after in zip(gate["trials"], final["trials"], strict=True):
        assert before["request_sha"] == after["request_sha"]
        assert before["passed"] and not after["passed"] and not after["reused"]


@pytest.mark.parametrize("target, engine", [("prompt", "gepa"), ("skill", "skillopt")])
def test_procurement_on_site(campaign, site, fake, monkeypatch, target, engine):
    client, factory = site
    bundle, spec, runs, results, _ = campaign
    run = runs[target][engine]
    monkeypatch.setenv("LOOPFORGE_EVAL_APIS", encode([{**APIS[0], "model": bundle.config.model}]))
    monkeypatch.setattr(subprocess, "Popen", web.isolated)
    groups = {"train": [], "validation": [], "locked_test": []}
    for row in bundle.items.values():
        groups[spec["families"][row.family]].append(encode(row.model_dump()))
    task = {
        "project_id": 1,
        "name": TITLE,
        "original": "测试旧版",
        "candidate": bundle.skill if target == "skill" else BODY,
        "target": target,
        "grader": "json",
        "baseline": True,
        "dataset": "\n".join(groups["train"]),
        "repeats": 1,
        "apis": ["one"],
    }
    plan = client.post(AUTO + "preview", json=task).json()
    ready = {
        "plan_ids": plan["plan_ids"],
        "seals": plan["seals"],
        "approve_budget": plan["budget"],
        "access_token": LIVE,
    }
    assert client.post(AUTO + "runs", json=ready).status_code == 202

    def assess(api, payload):
        prompt = render(payload["messages"])
        return web.reply(answer(prompt) if BODY in prompt else "{}")

    monkeypatch.setattr(text, "send", assess)
    assert worker.work_once(factory) == "completed"
    requested = {
        "variant": "V2",
        "goal": spec["goal"],
        "critical_fields": spec["critical"],
        "validation": "\n".join(groups["validation"]),
        "locked_test": "\n".join(groups["locked_test"]),
        "max_target_calls": spec["target_limit"],
        "max_optimizer_calls": spec["edit_limit"],
    }
    if target == "prompt":
        requested["rounds"] = spec["rounds"]
    queued = []
    monkeypatch.setattr(optimization, "_run_in_background", queued.append)
    preview = client.post(web.URL + "/preview", json=requested)
    assert preview.status_code == 200, preview.text
    confirm = dict(requested, seal=preview.json()["seal"], approved=True, access_token=LIVE)
    response = client.post(web.URL + "/start", json=confirm)
    assert response.status_code == 202, response.text
    [run_id] = queued
    # Replay recorded messages once, allowing a different ordering within concurrent
    # analyst calls. All other model inputs and responses must match exactly.
    answers, editors = [], {}
    for e in [*run["edits"], *run["native"].get("cross", [])]:
        if "messages" in e:
            editors.setdefault(render(e["messages"]), []).append(e["response"])

    def respond(api, payload):
        messages = payload["messages"]
        prompt = render(messages)
        if messages[0]["content"].startswith(TITLE):
            answers.append(fingerprint(payload))
            return web.reply(answer(prompt))
        return web.reply(editors[prompt].pop(0))

    monkeypatch.setattr(text, "send", respond)
    asyncio.run(LoopRunner(factory).execute(run_id))
    assert not any(editors.values())
    report = client.get(f"/api/runs/{run_id}/report").json()
    search = report["candidate_comparison"]["search"]
    costs = report["resource_consumption"]
    assert costs["target_calls"] == len(answers) == run["calls"]["target"] + 12
    assert costs["optimizer_calls"] == run["calls"]["optimizer"]
    expected = [t["request_sha"] for b in run["batches"] for t in b["trials"] if not t["reused"]]
    winner = run["versions"][str(run["milestones"]["final"])]
    expected.extend(
        fingerprint(request_body(bundle, target, body, uid))
        for body in (BODY, winner)
        for uid in bundle.items
        if uid.startswith("t")
    )
    assert answers == expected
    if target == "skill":
        assert search["upstream"]["best_origin"] == run["native"]["best_origin"]
    else:
        assert search["upstream_best_index"] == run["native"]["best_idx"]
    with factory() as db:
        selected = db.get(m.Candidate, report["recommended_candidate_id"])
        assert selected.artifact_version.content.endswith(winner)
        for attempt, step in zip(search["attempts"], run["steps"], strict=True):
            for field in (
                "development_ids",
                "feedback_sha",
                "progress_sha",
                "development_progress",
            ):
                assert attempt[field] == step[field]
            content = db.get(m.Candidate, attempt["candidate_id"]).artifact_version.content
            assert content.endswith(run["versions"][str(step["proposal"])])
        for online, offline in zip(search["batches"], run["batches"], strict=True):
            assert online["scores"] == [int(t["passed"]) for t in offline["trials"]]
            assert [db.get(m.Execution, i).answer for i in online["execution_ids"]] == [
                t["answer"] for t in offline["trials"]
            ]
    scores = results["targets"][target]["scores"][engine]
    summary = json.loads(report["summary"])
    for version, name in (("original", "baseline"), ("final", "candidate")):
        assert summary[f"locked_test_{name}_score"] == pytest.approx(
            scores["scores"][version]["passed"] / 6
        )
    assert summary["locked_test_passed"] == (scores["decision"] == "eligible_for_review")


def test_exact_values_at_wire(site, tmp_path, monkeypatch):
    from apps.api.app.iteration_offline import Lane
    from scripts.codex_transport import Sessions
    from scripts.iteration_offline import bind

    monkeypatch.setattr(subprocess, "Popen", web.isolated)
    root = tmp_path / "exact"
    bundle, spec = procurement(root)
    (root / "config.yaml").write_text((root / "config.yaml").read_text().replace("json", "exact"))
    (root / "dataset.jsonl").write_text(
        "\n".join(
            encode(dict(r.model_dump(), expected="  X " if r.id == "da" else "\tY\n"))
            for r in bundle.items.values()
        )
    )
    bundle = Bundle(root)
    spec["critical"] = []
    calls = []

    def invoke(ticket, prompt):
        stage = ticket["stage"]
        value = (
            "X"
            if stage in ("development", "validation")
            else propose(ticket["round"], stage, prompt)
        )
        calls.append((ticket, prompt, value))
        return f"exact-{ticket['n']}", USAGE.copy(), value

    session = Sessions(tmp_path, limit=600, reserve=0, invoke=invoke)
    with site[1]() as db:
        _, runs = bind(db, bundle, spec)
        for target, engine in (("skill", "skillopt"), ("prompt", "gepa")):
            lane = Lane(
                bundle, runs[target][1], target, engine, spec, session.model(target, engine)
            )
            run = asyncio.run(lane.search())
            check_edits(run, target, calls)
            damaged = list(calls)
            i, (t, p, r) = next(
                (i, row)
                for i, row in enumerate(calls)
                if row[0]["target"] == target
                and row[0]["stage"] in ("analyst", "gepa")
                and '"  X "' in row[1]
            )
            assert '"X"' in p and '"\\tY\\n"' in p
            damaged[i] = (t, p.replace('"  X "', '"X"'), r)
            with pytest.raises(AssertionError):
                check_edits(run, target, damaged)


def test_observed_recovery_reaches_next_reflection(tmp_path):
    # Move A's relapse and recovery forward by one step, so there is a
    # subsequent ordinary rollout. Keep the official decisions untouched.
    def swap(t, prompt, response):
        if (
            t["stage"] == "development"
            and t["case"] in ("da", "de")
            and any(v in prompt.splitlines() for v in LINES[2:4])
        ):
            fields = json.loads(response)
            fields["签批"] = not fields["签批"]
            return encode(fields)
        return response

    _, _, frozen, _, calls = run_packet(tmp_path, swap)
    for target, lanes in frozen.items():
        for engine, run in lanes.items():
            first, again, recovered = [
                s["development_progress"]["by_case"]["da"] for s in run["steps"][1:]
            ]
            assert first["fixed"] and again["first_repair_relapsed"]
            assert recovered["recovered_after_relapse"]
            assert any(
                t["target"] == target
                and t["engine"] == engine
                and t["round"] == 4
                and t["stage"] in ("direct", "gepa", "analyst")
                and (engine != "skillopt" or "Successful Trajectories" in prompt)
                and encode(recovered) in prompt
                for t, prompt, _ in calls
            )
            check_edits(run, target, calls)
