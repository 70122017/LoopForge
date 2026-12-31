"""P2 integration. No provider secrets, sockets, or real holdout answers used."""

import socket
import sys
from collections import Counter
from itertools import chain

import httpx
import pytest

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, lines, parse
from packages.experiments.runner import Limits
from scripts import observatory_pilot as p
from scripts import observatory_pilot_data as data
from scripts.observatory_pilot_mock import scripted
from scripts.observatory_pilot_report import compare
from tests.observatory_samples import observatory_samples as observatory_samples  # noqa: PLC0414

read = p.study.read


def forbidden(*args, **kwargs):
    pytest.fail("unexpected network or credential access")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(p.study, "credential", forbidden)


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    folder = tmp_path_factory.mktemp("pilot") / "mock"
    requests = []

    def watch(payload):
        raw = encode(payload)
        if "模拟源" in raw:
            assert (folder / "opened.json").is_file() and (folder / "frozen.json").is_file()
        assert payload["thinking"] == {"type": "disabled"}
        requests.append(payload)
        return scripted(payload)

    with pytest.MonkeyPatch.context() as guard:
        guard.setattr(socket.socket, "connect", forbidden)
        guard.setattr(p.study, "credential", forbidden)
        guard.setattr(data, "HOLDOUT", folder / "does-not-exist")
        p.run(folder, p.preview(True, replay_v1=True), watch)
    return folder, requests


def test_cli_is_opt_in(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pilot"])
    p.main()
    preview = parse(capsys.readouterr().out)
    assert preview["seal"] == fingerprint(p.preview())
    assert p.preview()["total"] == {"micro_cny": 3000000, "requests": 1344}
    assert p.preview(True, replay_v1=True)["total"]["requests"] == 800
    assert p.preview()["per_lane"] == {"micro_cny": 1000000, "requests": 320}
    assert p.preview(True, replay_v1=True)["per_lane"]["requests"] == 180
    with pytest.raises(ValueError, match="offline replay only"):
        p.preview(False, replay_v1=True)
    monkeypatch.setattr(
        sys, "argv", ["pilot", "--confirm", fingerprint(p.preview(True, replay_v1=True))]
    )
    with pytest.raises(ValueError, match="changed pilot plan"):
        p.main()


def test_holdout_input_contract_and_oracle():
    groups = read(data.HOLDOUT)
    assert groups != data.fixture()
    data.check_groups(groups)
    assert len(groups) == 4
    for params in chain.from_iterable(groups.values()):
        rain, wind, sight, urgent, window, cal, wanted = map(int, params.split("/"))
        closed = rain == 1 or wind > 11
        n = sum(1 for i in range(1, wanted + 1) if cal + 10 * i + 5 <= window)
        if closed or (not urgent and sight <= 4):
            n = 0
        assert data.expected(params) == {
            "处置": "封闭" if closed else "执行" if n else "暂缓",
            "曝光帧": n,
            "拍摄分钟": n * 10,
            "开顶": n > 0,
        }
    bundle, _ = data.training()
    groups[next(iter(groups))][0] = bundle.items["d01"].input["观测参数"]
    with pytest.raises(ValueError, match="duplicate"):
        data.check_groups(groups)
    with pytest.raises(ValueError, match="changed holdout"):
        data.open_panel(bundle, True, "changed")


def test_shared_prefix_and_real_messages(completed):
    folder, requests = completed
    frozen = read(folder / "frozen.json")
    runs = read(folder / "training.json")
    report = read(folder / "report.json")
    assert frozen["training_sha"] == fingerprint(runs)
    assert frozen["seed"]["requests"] == 28
    assert frozen["prefix_calls"] == len(runs["off"]["steps"][0]["edit_stages"]) + 12 + 16
    assert frozen["through_first"]["requests"] == 28 + frozen["prefix_calls"]
    assert report["feedback_rounds"] == {"off": [], "on": [2, 3, 4]}
    off, on = runs["off"], runs["on"]
    assert off["prefix_sha"] == on["prefix_sha"]
    assert off["steps"][0] == on["steps"][0]
    assert off["steps"][1]["feedback_sha"] != on["steps"][1]["feedback_sha"]
    assert off["steps"][1]["progress_sha"] == on["steps"][1]["progress_sha"]
    for run in runs.values():
        assert len(run["steps"]) == 4
        assert run["milestones"]["third"] == run["steps"][2]["retained"]
        assert len(run["steps"][1]["development_progress"]["by_case"]) > 0
        assert run["meter"]["including_shared"]["requests"] == sum(run["calls"].values())
        assert run["meter"]["including_shared"]["requests"] <= 180
    assert (
        sum(x["meter"]["exclusive"]["requests"] for x in runs.values()) + 28
        == frozen["meter"]["requests"]
    )
    assert report["meter"] == {"requests": len(requests), "micro_cny": 1200 * len(requests)}
    assert (
        report["meter"]["requests"]
        == frozen["meter"]["requests"] + read(folder / "opened.json")["planned"]
    )
    assert report["unsettled"] == 0
    assert not [
        r for r in lines(folder / "attempts.jsonl") if r.get("label", "").startswith("on-edit-1")
    ]
    view = report["assessments"]["on"]
    assert view["research"]["recovered_after_harm"] == 6
    assert view["research"]["training_cost"] == runs["on"]["meter"]
    assert view["delivery_risk"]["decision"] == report["arms"]["on"]["decision"]
    assert report["favorable_signal"] is False


def test_isolation_and_repeat_accounting(completed):
    folder, requests = completed
    bundle, _ = data.training()
    selection = [i.input["观测参数"] for uid, i in bundle.items.items() if uid.startswith("v")]
    seed = Counter(fingerprint(q) for q in requests[:28])
    assert len(seed) == 28 and not set(seed).intersection(fingerprint(q) for q in requests[28:])
    for q in requests:
        if q["temperature"] != 0:
            assert all(x not in encode(q) for x in selection)
            assert "模拟源" not in encode(q)
        else:
            assert "expected" not in encode(q)
            assert len(q["messages"]) == 2
    tested = read(folder / "acceptance.json")
    assert tested["unique_bodies"] == 5
    assert len(tested["trials"]) == 160
    assert set(Counter(r["request_sha"] for r in tested["trials"]).values()) == {2}
    assert len([q for q in requests if "模拟源" in encode(q)]) == 160
    entry = read(folder / "report.json")["arms"]["on"]
    assert len(entry["recovered_after_harm"]) == 6
    assert entry["recovered_after_harm"] == entry["first_to_second"]["harmed_ids"]
    assert entry["recovered_after_relapse"] == []
    assert entry["continuous"]
    with pytest.raises(FileExistsError):
        p.run(folder, p.preview(True, replay_v1=True), forbidden)


def test_rejection_is_not_a_new_parent(tmp_path):
    def reject(payload):
        reply = scripted(payload)
        if payload["temperature"] == 0:
            reply["choices"][0]["message"]["content"] = "{}"
        return reply

    folder = tmp_path / "reject"
    report = p.run(folder, p.preview(True, replay_v1=True), reject)
    assert report["feedback_observed"] is False and report["favorable_signal"] is None
    assert read(folder / "opened.json")["planned"] == 32
    for run in read(folder / "training.json").values():
        assert all(x["retained"] == x["parent"] == 0 for x in run["steps"])
        assert run["milestones"]["first"] is None
    for row in report["arms"].values():
        assert row["first_retention"] is None
        assert row["second_retention"]["rate"] is None
        assert row["third_to_final"]["unchanged_body"] and not row["continuous"]


@pytest.mark.parametrize("fault", ["mismatch", "short"])
def test_no_replay_fallback(tmp_path, fault):
    meter = p.Meter(tmp_path)
    t = p.PilotTransport(
        tmp_path, forbidden, meter, "on", prefix=[] if fault == "short" else [("bad", "fake")]
    )
    with pytest.raises(ValueError, match="request mismatch"):
        t.dispatch("test", {"max_tokens": 10})
    assert meter.count == 0


def test_first_analyst_replay_permutation_counts_and_history(tmp_path, monkeypatch):
    """Force an out-of-order delivery even when the OS schedules both runs identically."""
    bundle, bindings = data.training()
    meter = p.Meter(tmp_path)
    prefix = []

    def answer(payload):
        content = payload["messages"][1]["content"] + str(meter.count)
        return {
            "usage": {"prompt_tokens": 4, "completion_tokens": 5},
            "choices": [{"message": {"content": content}}],
        }

    def lane(name):
        model = p.PilotTransport(
            tmp_path,
            answer if name == "off" else forbidden,
            meter,
            name,
            prefix=prefix,
            parallel=True,
        )
        obj = p.PilotLane(bundle, bindings, "skill", "skillopt", p.SPEC, model)
        obj.sources = {
            i: (obj.versions[0], {"feedback_sha": "f", "progress_sha": "p"}) for i in (1, 2)
        }
        obj.steps = [{"decision": "accept"}]
        return obj

    def edit(obj, text, stage="analyst"):
        return obj.edit(1, stage, ["system", text], obj.versions[0])

    monkeypatch.setattr(p.Lane, "feedback", lambda *args: {})
    off = lane("off")
    assert [edit(off, key) for key in "aba"] == ["a1", "b2", "a3"]
    assert edit(off, "m", "merge") == "m4"
    off.feedback(2, 1)
    recorded = prefix.copy()

    for fault in ("none", "missing", "parent", "response", "history"):
        on = lane("on")
        on.prefix_digest = off.prefix_digest
        assert [edit(on, key) for key in "baa"] == ["b2", "a1", "a3"]
        if fault != "missing":
            assert edit(on, "m", "merge") == "m4"
        if fault == "none":
            on.feedback(2, 1)
            assert on.model.prefix is None
            assert [row["response"] for row in on.edits] == ["b2", "a1", "a3", "m4"]
        else:
            if fault == "response":
                on.edits[0]["response"] = "a1"
            if fault == "history":
                on.steps[0]["decision"] = "reject"
            with pytest.raises(ValueError, match="history mismatch"):
                on.feedback(2, 0 if fault == "parent" else 1)
            assert on.model.prefix is not None
    assert prefix == recorded and meter.count == 4


@pytest.mark.parametrize("parallel", [True, False])
def test_replay_never_scans_across_serial_calls_or_legacy_requests(tmp_path, monkeypatch, parallel):
    monkeypatch.setattr(p.study.Transport, "dispatch", lambda self, job, payload: payload)
    prefix = []
    off = p.PilotTransport(tmp_path, forbidden, None, "off", prefix=prefix, parallel=parallel)
    analyst = "edit-1-analyst"
    calls = [
        (analyst, "a"),
        (analyst, "b"),
        ("edit-1-merge", "m"),
        (analyst, "c"),
        ("answer", "x"),
        ("answer", "y"),
        ("edit-2-analyst", "d"),
        ("edit-2-analyst", "e"),
    ]
    for call in calls:
        off.dispatch(*call)
    on = p.PilotTransport(tmp_path, forbidden, None, "on", prefix=prefix, parallel=parallel)
    forbidden_at = {
        0: [(analyst, "changed"), calls[2], calls[3]] + ([] if parallel else [calls[1]]),
        1: [calls[0]],
        4: [calls[5]],
        6: [calls[7]],
        8: [calls[-1]],
    }
    for i in range(len(calls) + 1):
        for bad in forbidden_at.get(i, []):
            with pytest.raises(ValueError, match="request mismatch"):
                on.dispatch(*bad)
            assert on.index == i
        if i < len(calls):
            assert on.dispatch(*calls[i]) == calls[i][1]


def test_replay_history_mismatch_stops_before_next_edit(tmp_path, monkeypatch):
    original = p.PilotLane.record

    def mismatch(lane, *args, **kwargs):
        original(lane, *args, **kwargs)
        if lane.model.name == "on":
            lane.steps[-1]["decision"] = "tampered"

    monkeypatch.setattr(p.PilotLane, "record", mismatch)
    folder = tmp_path / "diverged"
    with pytest.raises(ValueError, match="history mismatch"):
        p.run(folder, p.preview(True, replay_v1=True), scripted)
    assert not (folder / "on-answers.jsonl").exists()
    assert not (folder / "opened.json").exists()


@pytest.mark.parametrize("scope", ["lane_count", "lane_cost", "total_count", "total_cost"])
def test_budget_block_before_send(tmp_path, scope):
    m = p.Meter(tmp_path)
    if scope.startswith("lane"):
        m.begin_lane(Limits(p.LANE.requests, 0) if scope.endswith("count") else Limits(0, 999999))
    else:
        m.count, m.used = (p.TOTAL.requests, 0) if scope.endswith("count") else (0, 2999999)
    before = m.mark()
    t = p.PilotTransport(tmp_path, forbidden, m, "on")
    with pytest.raises(ValueError, match="budget exceeded"):
        t.dispatch("answer", {"max_tokens": 1024})
    assert m.mark() == before


def test_retry_counts_shared_and_preserves_unsettled(tmp_path, monkeypatch):
    monkeypatch.setattr(p.study.time, "sleep", lambda _: None)
    m = p.Meter(tmp_path)
    m.begin_lane(Limits(p.LANE.requests - 1, 0))

    def timeout(payload):
        raise httpx.ReadTimeout("mock")

    t = p.PilotTransport(tmp_path, timeout, m, "off")
    with pytest.raises(ValueError, match="budget exceeded"):
        t.dispatch("answer", {"max_tokens": 1024})
    assert m.count == len(m.pending) == 1 and m.used > 0


@pytest.mark.parametrize("fault", ["funds", "requests", "tamper", "missing"])
def test_incomplete_or_unaffordable_batch_cannot_open(completed, tmp_path, fault):
    folder, _ = completed
    plan = read(folder / "plan.json")
    runs = read(folder / "training.json")
    freeze = read(folder / "frozen.json")
    meter = p.Meter(tmp_path, Limits(**plan["per_lane"]), Limits(**plan["total"]))
    if fault == "funds":
        freeze["meter"]["micro_cny"] = 2999999
    if fault == "requests":
        freeze["meter"]["requests"] = 799
    meter.count = freeze["meter"]["requests"]
    meter.used = freeze["meter"]["micro_cny"]
    p.write(tmp_path / "frozen.json", freeze)
    p.write(tmp_path / "training.json", runs)
    p.write(tmp_path / "plan.json", plan)
    if fault == "tamper":
        runs["on"]["versions"]["0"] = "changed"
    if fault == "missing":
        runs.pop("direct")
    with pytest.raises(ValueError, match="invalid freeze|budget exceeded"):
        p.evaluate(tmp_path, plan, forbidden, meter, None, runs, freeze)
    assert not (tmp_path / "opened.json").exists()


def test_report_fails_closed(completed):
    folder, _ = completed
    results = read(folder / "acceptance.json")
    results["trials"].pop()
    with pytest.raises(ValueError, match="unpaired"):
        compare(read(folder / "training.json"), results, p.SPEC["critical"])


def test_full_size_unique_snapshots(tmp_path, monkeypatch):
    # Keep the exact same rule behavior but produce distinct accepted texts.
    dispatch = p.PilotTransport.dispatch

    def tag(self, job, payload):
        text = dispatch(self, job, payload)
        if job.endswith("-direct"):
            reply = parse(text)
            reply["prompt"] += "\n# A"
            return encode(reply)
        if self.name == "on" and self.prefix is None and job.endswith(("-analyst", "-merge")):
            reply = parse(text)
            for edit in reply["edits"] + reply["patch"]["edits"]:
                edit["content"] += "\n# C"
            return encode(reply)
        return text

    monkeypatch.setattr(p.PilotTransport, "dispatch", tag)
    folder = tmp_path / "maximum"
    report = p.run(folder, p.preview(True, replay_v1=True), scripted)
    assert read(folder / "acceptance.json")["unique_bodies"] == 12
    assert read(folder / "opened.json")["planned"] == 384
    assert report["meter"]["requests"] == read(folder / "frozen.json")["meter"]["requests"] + 384
    assert report["meter"]["requests"] <= 800


def test_validation_cannot_be_reflected(tmp_path):
    bundle, bindings = data.training()
    transport = p.PilotTransport(tmp_path, forbidden, p.Meter(tmp_path), "off")
    lane = p.PilotLane(bundle, bindings, "skill", "skillopt", p.SPEC, transport)
    with pytest.raises(ValueError, match="validation leakage"):
        lane.edit(1, "analyst", ["system", bundle.items["v01"].input["观测参数"]], lane.versions[0])
    assert transport.ledger.count == 0
    with pytest.raises(ValueError, match="non-development"):
        lane.reference("v01")


def test_shared_retry_is_counted_once_globally_but_by_every_arm(tmp_path):
    attempted = 0

    def throttle(payload):
        nonlocal attempted
        attempted += 1
        if attempted == 1:
            raise p.study.Throttled
        return scripted(payload)

    folder = tmp_path / "retry"
    result = p.run(folder, p.preview(True, replay_v1=True), throttle)
    assert result["meter"]["requests"] == attempted
    assert read(folder / "frozen.json")["seed"]["requests"] == 29
    for arm in read(folder / "training.json").values():
        assert arm["meter"]["including_shared"]["requests"] == sum(arm["calls"].values()) + 1


def test_halted_test_cannot_publish_or_reopen(tmp_path):
    folder = tmp_path / "broken"

    def halt(payload):
        if "模拟源" in encode(payload):
            raise RuntimeError("broken test")
        return scripted(payload)

    with pytest.raises(RuntimeError, match="broken test"):
        p.run(folder, p.preview(True, replay_v1=True), halt)
    assert (folder / "opened.json").exists()
    assert not (folder / "report.json").exists()
    assert read(folder / "meter.json")["unsettled"] == 1
    with pytest.raises(FileExistsError):
        p.run(folder, p.preview(True, replay_v1=True), forbidden)


def test_preflight_accounts_for_observed_tokens_and_retries(tmp_path):
    meter = p.Meter(tmp_path)
    for cost in (0, 2200, 3300):
        item = meter.reserve("on-answer", "mock", {})
        meter.settle(item, {"prompt_tokens": cost // 2, "completion_tokens": 0}, 0)
    assert meter.preflight(384)["per_answer_micro"] == 2750
    meter.used = 2_000_000
    with pytest.raises(ValueError, match="budget exceeded"):
        meter.preflight(384)


def test_plan_and_live_provider_cannot_be_mixed(tmp_path, monkeypatch):
    plan = p.preview(True, replay_v1=True)
    plan["total"]["requests"] += 1
    with pytest.raises(ValueError, match="wrong mode or plan"):
        p.run(tmp_path / "altered", plan, forbidden)
    with pytest.raises(ValueError, match="wrong mode or plan"):
        p.run(tmp_path / "real", p.preview(), scripted)
    monkeypatch.setattr(p.study.Provider, "__init__", lambda self: None)
    with pytest.raises(ValueError, match="wrong mode or plan"):
        p.run(tmp_path / "wrong", p.preview(True, replay_v1=True), p.study.Provider())
    assert not list(tmp_path.iterdir())


def test_official_pilot_from_plan_through_acceptance(tmp_path, monkeypatch):
    from apps.api.app.iteration_offline import verify_trace

    folder = tmp_path / "official"
    monkeypatch.setattr(data, "HOLDOUT", tmp_path / "unused")
    plan = p.preview(True)
    report = p.run(folder, plan, scripted)
    assert report["offline"] and not report["unsettled"]
    assert report["feedback_rounds"] == {"off": [], "on": [2, 3, 4]}
    assert read(folder / "opened.json")["planned"] == len(
        read(folder / "acceptance.json")["trials"]
    )
    runs = read(folder / "training.json")
    assert runs["off"]["prefix_sha"] == runs["on"]["prefix_sha"]
    bundle, bindings = data.training()
    ids = [b.case.case for b in bindings if b.partition == "train"]
    hidden = [
        bundle.items[b.case.case].input["观测参数"] for b in bindings if b.partition == "validation"
    ]
    for name in ("on", "off"):
        r = runs[name]
        native = r["native"]
        assert native["recipe"] == plan["skillopt_training"]["recipe"]
        assert native["revision"] == plan["skillopt_training"]["revision"]
        assert native["profile"] == "official_defaults"
        epochs = native["trace"]["epochs"]
        assert [x["edit_budget"] for x in epochs] == [[4], [3], [2], [2]]
        assert [x["slow_pairs"] for x in epochs] == [0, 16, 16, 16]
        assert [x["meta_used"] for x in epochs] == [False, False, True, True]
        assert all(x["meta_generated"] for x in epochs[1:])
        assert [x["slow_action"] for x in epochs[1:]] == ["force_accept"] * 3
        assert native["current_origin"] == "slow_update_epoch_04"
        assert native["best_origin"] == "step_0004"
        assert r["milestones"]["final"] == 4
        assert r["steps"][2]["parent"] == "slow_update_epoch_02"
        cross = native["cross"]
        assert Counter(x["phase"] for x in cross) == {
            "rollout_prev": 3,
            "rollout_curr": 3,
            "slow_update": 3,
            "meta_skill": 3,
        }
        assert not any(s in encode([r["edits"], cross]) for s in hidden)
        assert sum(r["calls"].values()) == r["meter"]["including_shared"]["requests"]
        assert r["calls"]["optimizer"] == len(r["edits"]) + 6
        assert r["calls"]["target"] == sum(
            not t["reused"] for b in r["batches"] for t in b["trials"]
        )
        verify_trace(r, ids)
        first = cross.pop(0)
        with pytest.raises(ValueError, match="rollout pair"):
            verify_trace(r, ids)
        cross.insert(0, first)
        next(x for x in cross if "messages" in x)["messages"][0] += "changed"
        with pytest.raises(ValueError, match="cross-epoch edit"):
            verify_trace(r, ids)


def test_slow_update_regression_reaches_frozen_working_track(tmp_path, monkeypatch):
    """The scripted training trajectory is unchanged. Only the actual post-update text fails."""
    monkeypatch.setattr(data, "HOLDOUT", tmp_path / "never-opened")
    folder = tmp_path / "negative"
    faults = []

    def degrade(payload):
        answer = scripted(payload)
        system, user = [m["content"] for m in payload["messages"]]
        if "模拟源" in user and "模拟修订2" in system and "mock slow guidance" in system:
            assert (folder / "frozen.json").exists() and (folder / "opened.json").exists()
            faults.append(fingerprint(payload))
            answer["choices"][0]["message"]["content"] = "{}"
        return answer

    report = p.run(folder, p.preview(True), degrade)
    assert len(faults) == 32 and len(set(faults)) == 16
    freeze = read(folder / "frozen.json")
    assert read(folder / "opened.json")["planned"] == 10 * 16 * 2
    for arm in ("on", "off"):
        snapshot = freeze["snapshots"][arm]
        assert snapshot["working_2"] != snapshot["best_2"] == snapshot["second"]
        assert snapshot["working_3"] == snapshot["ordinary_3"]
        assessment = report["assessments"][arm]
        assert assessment["coverage"]["status"] == "measured"
        curve = assessment["trajectory"]
        assert curve["rounds"][0]["slow_update"] is None
        step = curve["rounds"][1]
        assert step["working_version_id"] == "slow_update_epoch_02"
        assert step["working_score"] == 0 and step["best_score"] == 20
        assert step["slow_update"]["harmed"] == 20 and step["slow_update"]["fixed"] == 0
        assert curve["rounds"][2]["slow_update"]["unchanged_body"] is True
        assert curve["best"]["after_second"] == 12 and curve["working"]["after_second"] == 32
        assert curve["working"]["recovered_after_relapse"]
        assert report["arms"][arm]["second_to_final"] == curve["best"]["second_to_final"]
        assert assessment["selection"]["snapshots"]["final"] == snapshot["best_4"]
    assert all(
        r["slow_update"] is None for r in report["assessments"]["direct"]["trajectory"]["rounds"]
    )


def test_extra_working_text_is_reserved_before_opening(tmp_path, monkeypatch):
    from packages.loop_core.budget import ResourceBudgetExhausted

    monkeypatch.setattr(data, "HOLDOUT", tmp_path / "never-opened")
    monkeypatch.setattr(data, "open_panel", forbidden)
    monkeypatch.setitem(p.SPEC, "acceptance_limit", 319)
    folder = tmp_path / "one-short"
    with pytest.raises(ResourceBudgetExhausted):
        p.run(folder, p.preview(True), scripted)
    assert (folder / "frozen.json").exists()
    assert not (folder / "opened.json").exists()
    assert not (folder / "test-answers.jsonl").exists()
