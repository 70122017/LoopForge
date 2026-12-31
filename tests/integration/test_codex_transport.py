"""Subscription transport contract. No login, CLI, provider or network."""

import asyncio
import json
import shutil
import socket
from collections import Counter

import pytest

from packages.evaluation.comparison import fingerprint
from packages.loop_core.budget import ResourceBudgetExhausted
from scripts import codex_iteration, codex_probe
from scripts.codex_transport import Sessions, serialize
from scripts.iteration_offline import EXAMPLE

_PARSE_CLI = codex_probe.answer

USAGE = {"input_tokens": 7, "cached_input_tokens": 4, "output_tokens": 3}
MESSAGES = [{"role": "system", "content": "  X "}, {"role": "user", "content": " Q "}]
REQUEST = {"model": "codex-subscription", "messages": MESSAGES, "temperature": 0, "max_tokens": 72}


@pytest.fixture(autouse=True)
def block(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("real network or subscription")

    monkeypatch.setattr(codex_probe, "answer", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def test_normalize_without_stripping_or_stringifying_roles(tmp_path):
    assert serialize(MESSAGES).endswith("  X \n Q ")
    assert serialize(["  X ", " Q "]) == serialize(MESSAGES)
    assert serialize(" single ") == serialize([{"role": "user", "content": " single "}])
    for bad in ([], [{}], b"text", [{"role": "tool", "content": "no"}], [1]):
        with pytest.raises(ValueError):
            serialize(bad)
    seen = []

    def reply(ticket, prompt):
        seen.append((ticket, prompt))
        return str(ticket["n"]), USAGE, "  X "

    journal = Sessions(tmp_path, limit=4, reserve=1, invoke=reply)
    model = journal.model("prompt", "gepa")
    assert model.answer(REQUEST) == "  X "
    assert model.fresh_answer(REQUEST) == "  X "
    model.edit(1, "gepa", "  one ", "parent")
    with pytest.raises(ResourceBudgetExhausted):
        model.fresh_answer(REQUEST)
    assert len(seen) == 3
    assert seen[0][0]["request_sha"] == fingerprint(REQUEST)
    assert seen[0][0]["prompt_sha256"] == codex_probe.digest(seen[0][1])
    assert seen[2][0]["body_sha"] == fingerprint("parent")


def test_subscription_preview_is_bound_to_mode_and_plan(tmp_path):
    root = shutil.copytree(EXAMPLE, tmp_path / "pack")
    (root / "config.yaml").write_text(
        (root / "config.yaml").read_text().replace("offline-script", "codex-subscription")
    )
    sim = json.loads((root / "simulation.json").read_text())
    settings = {k: sim[k] for k in ("goal", "critical", "seed", "families")}
    settings.update(
        rounds=4,
        target_limit=128,
        edit_limit=80,
        session_limit=880,
        acceptance_limit=160,
        acceptance_repeats=1,
    )
    (root / "iteration.json").write_text(json.dumps(settings))
    out = tmp_path / "out"
    preview = asyncio.run(codex_iteration.run(root))
    fixture = lambda *_: pytest.fail("must not send")
    with pytest.raises(ValueError, match="confirmation"):
        asyncio.run(codex_iteration.run(root, out, preview["seal"], invoke=fixture))
    assert not out.exists()


def _packet(tmp_path, **overrides):
    from tests.integration.test_codex_business import procurement

    root = tmp_path / "pack"
    _, spec = procurement(root)
    spec.update(overrides)
    (root / "iteration.json").write_text(json.dumps(spec))
    return root


def _result(ticket, prompt):
    from tests.integration.test_codex_business import answer, propose

    text = answer(prompt) if ticket["case"] else propose(ticket["round"], ticket["stage"], prompt)
    return f"thread-{ticket['n']}", USAGE, text


def _run(root, invoke, dest=None, *, resume=False):
    entry = codex_iteration.run
    plan = asyncio.run(entry(root, invoke=invoke))
    return asyncio.run(
        entry(root, dest or root.parent / "audit", plan["seal"], invoke=invoke, resume=resume)
    )


def test_timeout_receipt_and_resume_count_shared_seed_once(tmp_path):
    root = _packet(tmp_path)
    out = tmp_path / "audit"
    attempts = []

    def interrupt(ticket, prompt):
        attempts.append(ticket)
        if ticket["round"] == 2 and ticket["stage"] == "direct":
            raise TimeoutError("DO NOT SAVE THIS")
        return _result(ticket, prompt)

    with pytest.raises(RuntimeError, match="TimeoutError"):
        _run(root, interrupt)
    failed = json.loads((out / "interrupted.json").read_text())
    assert not failed["published"] and not failed["acceptance_opened"]
    assert not (out / "report.json").exists()
    assert failed["sessions"]["attempts"] == len(attempts)
    assert failed["sessions"]["without_receipt"] == 1
    assert failed["sessions"]["unknown_usage"] == 1
    assert "DO NOT SAVE THIS" not in "".join(p.read_text() for p in out.rglob("*.json"))
    replay_size = len(attempts) - 1

    def complete(ticket, prompt):
        attempts.append(ticket)
        return _result(ticket, prompt)

    report = _run(root, complete, resume=True)
    meter = report["sessions"]
    assert attempts[replay_size + 1]["request_sha"] == attempts[replay_size]["request_sha"]
    assert meter["prefix_replays"] == replay_size
    assert meter["attempts"] == len(attempts)
    assert meter["usage"]["input_tokens"] == (len(attempts) - 1) * 7
    assert meter["completed"] == len(attempts) - 1
    assert meter["shared_reuses"] > 0
    assert [t["n"] for t in attempts] == list(range(1, len(attempts) + 1))
    all_tickets = {t["n"]: t for t in attempts}
    for record in json.loads((out / "shared.json").read_text()):
        assert record["stage"] in {"development", "validation"}
        assert not record["fresh"] and record["batch"] in {0, 1}
        src = all_tickets[record["source"]]
        assert all(record[k] == src[k] for k in ["request_sha", "body_sha", "case", "stage"])
    with pytest.raises(ValueError, match="cannot resume"):
        _run(root, complete, resume=True)


@pytest.mark.parametrize("failure", ["truncated", "empty", "request"])
def test_partial_output_never_enters_feedback(tmp_path, failure):
    root = _packet(tmp_path)
    attempted = []

    def fail(ticket, prompt):
        attempted.append(ticket)
        if failure == "request":
            raise OSError("hidden")
        if failure == "empty":
            return "t", USAGE, ""
        raise codex_probe.TurnError("output_truncated", USAGE)

    with pytest.raises(RuntimeError):
        _run(root, fail)
    assert len(attempted) == 1
    out = tmp_path / "audit"
    assert not (out / "training.json").exists() and not (out / "opened.json").exists()
    status = json.loads((out / "interrupted.json").read_text())["sessions"]
    assert status["attempts"] == 1 and not status["completed"]
    assert status["usage"] == ({} if failure == "request" else USAGE)


@pytest.mark.parametrize("mode", ["training", "reserve", "acceptance", "after_open"])
def test_budget_and_open_boundary(tmp_path, mode):
    overrides = {
        "training": {"target_limit": 6},
        "reserve": {"session_limit": 241},
        "acceptance": {"acceptance_limit": 1},
        "after_open": {},
    }[mode]
    root = _packet(tmp_path, **overrides)
    calls = Counter()

    def invoke(ticket, prompt):
        calls[ticket["stage"]] += 1
        if ticket["stage"] == "locked_test":
            raise TimeoutError()
        return _result(ticket, prompt)

    with pytest.raises(RuntimeError if mode == "after_open" else ResourceBudgetExhausted):
        _run(root, invoke)
    out = tmp_path / "audit"
    assert not (out / "report.json").exists()
    assert (out / "opened.json").exists() == (mode == "after_open")
    assert calls["locked_test"] == int(mode == "after_open")
    if mode == "after_open":
        with pytest.raises(ValueError, match="cannot resume"):
            _run(root, invoke, resume=True)
        assert calls["locked_test"] == 1
    else:
        # These three plans are provably impossible. The preview now rejects
        # each one before starting training or reserving any heldout input.
        assert not calls and not out.exists()


@pytest.mark.parametrize(("target", "total", "expected"), [(6, 1500, 6), (240, 241, 1)])
def test_runtime_limits_without_plan_precheck(tmp_path, target, total, expected):
    # Preserve the original 6-call lane stop and 1-call reserve stop separately.
    calls = []

    def answer(ticket, prompt):
        calls.append(ticket)
        return str(ticket["n"]), USAGE, "ok"

    sessions = Sessions(
        tmp_path,
        limit=total,
        reserve=240,
        invoke=answer,
        per_lane={"target": target, "optimizer": 64},
    )
    model = sessions.model("skill", "direct")
    with pytest.raises(ResourceBudgetExhausted):
        for _ in range(7):
            model.fresh_answer(REQUEST)
    assert sessions.summary()["attempts"] == len(calls) == expected
    assert sessions.summary()["unused_reserve"] == 240


def test_resume_never_reuses_changed_inputs_or_crosses_merge(tmp_path):
    def respond(t, p):
        return str(t["n"]), USAGE, f"reply{t['n']}"

    def model(resume):
        return Sessions(tmp_path, limit=8, reserve=0, invoke=respond, resume=resume).model(
            "skill", "skillopt"
        )

    first = model(False)
    for stage, arg in (("analyst", "A"), ("analyst", "B"), ("merge", "M"), ("analyst", "C")):
        first.edit(1, stage, [arg], "p")
    second = model(True)
    assert second.edit(1, "analyst", ["B"], "p") == "reply2"
    with pytest.raises(ValueError, match="diverged"):
        second.edit(1, "analyst", ["C"], "p")
    with pytest.raises(ValueError, match="diverged"):
        second.edit(1, "analyst", ["A"], "different parent")
    with pytest.raises(ValueError, match="diverged"):
        second.edit(2, "analyst", ["A"], "p")
    assert second.edit(1, "analyst", ["A"], "p") == "reply1"
    assert second.edit(1, "merge", ["M"], "p") == "reply3"
    assert second.edit(1, "analyst", ["C"], "p") == "reply4"
    assert second.edit(1, "analyst", ["C"], "p") == "reply5"
    path = tmp_path / "turns/00000001.json"
    path.write_text(path.read_text().replace("reply1", "wrong"))
    with pytest.raises(ValueError, match="invalid Codex receipt"):
        model(True)


@pytest.mark.parametrize("bad", ["directory", "last", "mode", "budget"])
def test_resume_requires_original_dispatch_ledger(tmp_path, bad):
    def fake(t, p):
        return "x", USAGE, "ok"

    settings = {"limit": 3, "reserve": 0, "invoke": fake}
    Sessions(tmp_path, **settings).model("prompt", "direct").answer(REQUEST)
    if bad == "directory":
        shutil.rmtree(tmp_path / "turns")
    elif bad == "last":
        (tmp_path / "turns/00000001.json").unlink()
    elif bad == "mode":
        settings["invoke"] = None
    else:
        settings["limit"] += 1
    with pytest.raises(ValueError):
        Sessions(tmp_path, **settings, resume=True)


def test_failed_parallel_analysis_is_a_bound_retry(tmp_path):
    sent = []

    def reply(t, p):
        sent.append(p[-1])
        if t["n"] in (2, 3):
            raise TimeoutError()
        return str(t["n"]), USAGE, f"reply{t['n']}"

    def load(resume):
        return Sessions(tmp_path, limit=5, reserve=0, invoke=reply, resume=resume).model(
            "skill", "skillopt"
        )

    one = load(False)
    one.edit(1, "analyst", ["A"], "p")
    with pytest.raises(RuntimeError):
        one.edit(1, "analyst", ["B"], "p")
    for i in [3, 4]:
        retry = load(True)
        with pytest.raises(ValueError, match="diverged"):
            retry.edit(1, "analyst", ["C"], "p")
        if i == 3:
            with pytest.raises(RuntimeError):
                retry.edit(1, "analyst", ["B"], "p")
        else:
            assert retry.edit(1, "analyst", ["B"], "p") == "reply4"
            assert retry.edit(1, "analyst", ["A"], "p") == "reply1"
    done = load(True)
    assert done.edit(1, "analyst", ["A"], "p") == "reply1"
    assert done.edit(1, "analyst", ["B"], "p") == "reply4"
    assert done.edit(1, "merge", ["M"], "p") == "reply5"
    assert sent == list("ABBBM")


def test_failed_retry_cannot_change_input_or_leak_provider_metadata(tmp_path):
    def fail(t, p):
        err = TimeoutError()
        err.usage = dict(USAGE, note="not-safe")
        raise err

    with pytest.raises(RuntimeError):
        Sessions(tmp_path, limit=4, reserve=0, invoke=fail).model("prompt", "gepa").answer(REQUEST)
    assert "not-safe" not in (tmp_path / "turns/00000001.json").read_text()
    restored = Sessions(tmp_path, limit=4, reserve=0, invoke=fail, resume=True)
    with pytest.raises(ValueError, match="diverged"):
        restored.model("prompt", "gepa").answer(dict(REQUEST, temperature=1))
    assert restored.summary()["attempts"] == 1


def test_independent_acceptance_scoped_across_output_dirs(tmp_path, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(
        codex_iteration, "registry_path", lambda *a, **kw: tmp_path / "index.sqlite", raising=False
    )
    root = _packet(tmp_path)

    def timeout(t, p):
        if t["stage"] == "locked_test":
            raise TimeoutError()
        return _result(t, p)

    with pytest.raises(RuntimeError):
        _run(root, timeout, tmp_path / "first")
    with pytest.raises(HTTPException) as rejection:
        _run(root, timeout, tmp_path / "second")
    assert rejection.value.status_code == 409
    assert not (tmp_path / "second").exists()
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from apps.api.app import models

    engine = create_engine(f"sqlite:///{tmp_path / 'index.sqlite'}")
    with Session(engine) as db:
        assert db.query(models.IterationInput).filter_by(partition="locked_test").count() == 2
        assert [
            row.locked_count
            for row in db.query(models.IterationFamily).filter_by(partition="locked_test")
        ] == [1]
    engine.dispose()


def test_same_ticket_receipt_cannot_move_between_studies(tmp_path):
    def fake(t, p):
        return "x", USAGE, "ok"

    one, two = tmp_path / "a", tmp_path / "b"
    for folder in (one, two):
        folder.mkdir()
        Sessions(folder, limit=3, reserve=0, invoke=fake, study=folder.name).model(
            "prompt", "gepa"
        ).answer(REQUEST)
    path = "turns/00000001.json"
    shutil.copyfile(one / path, two / path)
    with pytest.raises(ValueError, match="receipt"):
        Sessions(two, limit=3, reserve=0, invoke=fake, study=two.name, resume=True)


def test_resume_reclaims_own_unsent_preallocation(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from apps.api.app import iteration_inputs

    monkeypatch.setattr(
        codex_iteration, "registry_path", lambda *a, **kw: tmp_path / "index.sqlite"
    )
    root = _packet(tmp_path)
    entry = codex_iteration.run
    plan = asyncio.run(entry(root, invoke=_result))

    def timeout(t, p):
        raise TimeoutError()

    out = tmp_path / "a"
    with monkeypatch.context() as patch:
        # Simulate an unclean exit leaving the committed holdout reservation.
        patch.setattr(iteration_inputs, "release_unused", lambda *_: None)
        with pytest.raises(RuntimeError, match="TimeoutError"):
            asyncio.run(entry(root, out, plan["seal"], invoke=timeout))
    with pytest.raises(HTTPException):
        asyncio.run(entry(root, invoke=_result))
    with pytest.raises(RuntimeError, match="TimeoutError"):
        asyncio.run(entry(root, out, plan["seal"], invoke=timeout, resume=True))
    status = json.loads((out / "interrupted.json").read_text())
    assert status["sessions"]["attempts"] == 2
    assert asyncio.run(entry(root, invoke=_result))["seal"] == plan["seal"]


def test_cli_jsonl_through_full_study_without_process(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from tests.integration.test_codex_probe import events, stream

    root = _packet(tmp_path)
    calls = []
    current = {}

    def fake_process(cmd, *, input, cwd, env, **kwargs):
        if cmd == ["codex", "login", "status"]:
            return SimpleNamespace(stdout="Logged in using ChatGPT", stderr="")
        assert cmd == codex_probe.CLI
        assert current["prompt"] == input
        assert not ({"DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_HOME"} & env.keys())
        calls.append(current["ticket"])
        thread, _, reply = _result(calls[-1], input)
        return SimpleNamespace(stdout=stream(events(thread, reply)))

    monkeypatch.setattr(codex_probe, "subprocess", SimpleNamespace(run=fake_process))

    def invoke(t, p):
        current.update(ticket=t, prompt=p)
        return _PARSE_CLI(p)

    report = _run(root, invoke)
    assert report["external_calls"] == 0
    assert report["sessions"]["completed"] == len(calls) == 342
    assert report["sessions"]["usage"]["input_tokens"] == 30 * 342
    assert report["sessions"]["unused_reserve"] == 240 - 54
    assert report["sessions"]["unused"] == 1500 - 342


def test_concurrent_analysts_return_in_opposite_order(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import sleep

    first, second, finished = Event(), Event(), []

    def respond(ticket, prompt):
        if prompt.endswith("A"):
            assert second.wait(timeout=4)
        finished.append(ticket["n"])
        return str(ticket["n"]), USAGE, "reply" + prompt[-1]

    s = Sessions(tmp_path, limit=2, reserve=0, invoke=respond)
    m = s.model("skill", "skillopt")
    persist = s._persist

    def delayed(row, *, start=False):
        if start and row["ticket"]["n"] == 1:
            first.set()
            sleep(0.08)
        persist(row, start=start)

    monkeypatch.setattr(s, "_persist", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(m.edit, 1, "analyst", ["A"], "parent")
        assert first.wait(timeout=4)
        b = pool.submit(m.edit, 1, "analyst", ["B"], "parent")
        try:
            assert b.result(timeout=4) == "replyB"
        finally:
            second.set()
        assert a.result(timeout=4) == "replyA"
    assert finished == [2, 1]
    resumed = Sessions(tmp_path, limit=2, reserve=0, invoke=respond, resume=True)
    m = resumed.model("skill", "skillopt")
    assert m.edit(1, "analyst", ["B"], "parent") == "replyB"
    assert m.edit(1, "analyst", ["A"], "parent") == "replyA"
    assert resumed.summary()["attempts"] == resumed.summary()["prefix_replays"] == 2
