"""Real scoring and site persistence, archived replies or a local fixture only."""

import asyncio
import json
import socket
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from apps.api.app import evaluation_text as text
from apps.api.app import models as m
from apps.worker import evaluations as worker
from packages.evaluation.comparison import fingerprint
from packages.evaluation.evidence import (
    Projection,
    Receipt,
    database_values,
    freeze_cases,
    partition_plan,
    score_batch,
)
from packages.evaluation.skill_bundle import Bundle, encode
from packages.loop_core.runner import LoopRunner
from scripts.evaluation_evidence import audit, callback
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_auto import AUTO, BODY, LIVE, RUN
from tests.integration.test_evaluation_auto import fake as fake_fixture
from tests.integration.test_evaluation_auto import site as site_fixture
from tests.integration.test_evaluation_auto import team as team_fixture

team = team_fixture
site = site_fixture
fake = fake_fixture
PARTS = {"q1": "train", "q2": "validation", "q3": "locked_test"}


def book(root, grader="rules", reference=None, *, families=("a", "b", "c"), duplicate=False):
    config = {"version": 1, "business": "book", "model": "offline", "repeats": 2, "grader": grader}
    if grader == "numeric":
        config["abs_tol"] = 0.02
    if reference is None:
        reference = {"contains": ["门店", "闭店", "20:00"], "excludes": ["周日"]}
    (root / "config.yaml").write_text(encode(config))
    (root / "SKILL.md").write_text("---\nname: shop\ndescription: notice\n---\n写通知")
    (root / "dataset.jsonl").write_text(
        "\n".join(
            encode(
                {
                    "id": f"q{i}",
                    "family": family,
                    "prompt": "通知",
                    "input": {"店": 1 if duplicate else i},
                    "expected": reference
                    if i == 1 or grader != "rules"
                    else {"contains": [f"private-{i}"]},
                    "should_trigger": True,
                }
            )
            for i, family in enumerate(families, 1)
        )
    )
    bundle = Bundle(root)
    records = {}
    for i, (uid, item) in enumerate(bundle.items.items(), 10):
        question, gold = database_values(item)
        records[uid] = NS(id=i, question=question, expected_answer=gold, weight=1)
    return bundle, records


def batch(bundle, records, partition, answer):
    bindings = freeze_cases(bundle, records, PARTS)
    plan = partition_plan(bundle.plan("imported"), bindings, partition)
    rows = [Receipt(k, h, records[k.case].id, answer) for k, h in plan.expected()]
    return plan, bindings, rows


@pytest.mark.parametrize(
    "kind,ref,actual,passed",
    [
        ("numeric", "2.0", "1.98", True),
        ("numeric", "2", "2.021", False),
        ("exact", "通知", "通知 ", False),
        ("exact", "通知", "", False),
        ("exact", "通知", "通知", True),
        ("json", {"a": 1}, '{"a":1.0}', True),
        ("json", {"a": 1}, '{"a":true}', False),
        ("json", {"a": 1}, '{"a":1,"b":2}', False),
        ("json", {"a": 1}, '{"a":1,"a":1}', False),
        ("rules", {"contains": ["甲"]}, "乙", False),
        ("rules", {"max_length": 3}, "abc", True),
        ("strict_json", {"a": 1}, '{"a":1.0}', False),
        ("strict_json", {"a": 1}, '{"a":true}', False),
    ],
)
def test_legacy_and_site(tmp_path, kind, ref, actual, passed):
    bundle, records = book(tmp_path, kind, ref)
    plan, bindings, rows = batch(bundle, records, "development", actual)
    checked, output = score_batch(bundle, plan, bindings, rows)
    assert not checked.issues and len(output.development) == 8
    score = checked.valid[rows[0].key]
    assert score.passed is passed
    if kind == "strict_json":
        assert score.fields == {"a": "wrong_type"} and bundle.grader is None
        return
    item = records["q1"]
    item.expected_answer = bundle.reference(bundle.items["q1"])
    execution = NS(id=8, run_id=1, test_case_id=item.id, answer=actual, is_error=False)
    (result,) = asyncio.run(callback(bundle.grader, [item], [execution]))
    old = result.accuracy_observation
    assert old.passed is passed and result.scores["accuracy"] == float(passed)
    assert (old.fields, old.extra, old.reason) == (score.fields, score.extra, score.reason)


def test_partition_visibility_and_fail_closed(tmp_path):
    bundle, records = book(tmp_path)
    plan, bindings, rows = batch(bundle, records, "development", "门店闭店")
    assert bindings[0].partition == "train" and bindings[0].case.partition == "development"
    checked, output = score_batch(bundle, plan, bindings, rows[::-1])
    assert not checked.issues and not output.selection_scores
    assert "private" not in str(output)
    assert output.development[0]["errors"] == [
        {"field": "contains[2]", "status": "wrong_value", "condition": "20:00"}
    ]
    for broken in (
        rows[1:],
        rows + [rows[0]],
        [replace(rows[0], contract=rows[1].contract), *rows[1:]],
        [replace(rows[0], db_id=records["q2"].id), *rows[1:]],
        [replace(rows[0], failed=True), *rows[1:]],
        [replace(rows[0], answer=None), *rows[1:]],
    ):
        checked, output = score_batch(bundle, plan, bindings, broken)
        assert checked.issues and output == Projection()
    with pytest.raises(ValueError):
        partition_plan(bundle.plan("imported"), bindings, "locked_test")
    validation, bindings, vrows = batch(bundle, records, "validation", "private-2")
    assert "private-2" not in str(validation)
    checked, output = score_batch(bundle, validation, bindings, vrows)
    assert not checked.issues and output == Projection(selection_scores=(1.0,) * 8)
    assert score_batch(bundle, plan, bindings, vrows)[1] == Projection()
    with pytest.raises(ValueError):
        score_batch(bundle, validation, bindings[::-1], vrows)
    records["q1"].expected_answer = "other"
    with pytest.raises(ValueError, match="binding"):
        freeze_cases(bundle, records, PARTS)


@pytest.mark.parametrize(
    "families,dup",
    [(("manual", "b", "c"), False), (("A", " a ", "c"), False), (("a", "b", "c"), True)],
)
def test_no_fabricated_independence(tmp_path, families, dup):
    bundle, records = book(tmp_path, families=families, duplicate=dup)
    assert len(freeze_cases(bundle, records)) == 3
    with pytest.raises(ValueError):
        freeze_cases(bundle, records, PARTS)


@pytest.mark.parametrize("failed", [True, False])
def test_no_infrastructure_feedback(tmp_path, failed):
    bundle, records = book(tmp_path)
    item = records["q1"]
    execution = NS(id=8, run_id=1, test_case_id=item.id, answer=None, is_error=failed)
    (result,) = asyncio.run(callback(bundle.grader, [item], [execution]))
    assert result.accuracy_observation.passed is None
    assert result.accuracy_observation.status == ("failed" if failed else "missing_evidence")
    assert LoopRunner._identify_failures(None, [result], [item], [execution]) == []


def test_legacy_feedback_accepts_only_development(tmp_path):
    bundle, records = book(tmp_path)
    run = NS(
        phase=None,
        run_config={
            "dataset_split": {"train_ids": [10], "validation_ids": [11], "locked_test_ids": [12]}
        },
    )
    cases = list(records.values())
    executions = [
        NS(
            id=c.id,
            run_id=1,
            test_case_id=c.id,
            answer="错",
            is_error=False,
            trace=None,
            error_message=None,
        )
        for c in cases
    ]
    results = asyncio.run(callback(bundle.grader, cases, executions, run=run))
    assert [r.partition for r in results] == ["development", "validation", "locked_test"]
    failures = LoopRunner._identify_failures(None, results, cases, executions)
    assert [f["test_case_id"] for f in failures] == [10]
    assert "private" not in str(failures)
    executions[0].is_error = True
    assert LoopRunner._identify_failures(None, results, cases, executions) == []


def test_invalid_scorer_never_enters_reflection(tmp_path, monkeypatch):
    bundle, records = book(tmp_path)
    plan, bindings, rows = batch(bundle, records, "development", "门店闭店")

    def broken(*args, **kwargs):
        raise ValueError("private diagnostic")

    monkeypatch.setattr(bundle, "score", broken)
    checked, output = score_batch(bundle, plan, bindings, rows)
    assert len(checked.issues) == len(rows) and output == Projection()
    assert all(r["reason"] == "grading_error" for r in checked.issues)
    assert "private diagnostic" not in str(checked.issues)


def test_archived_receipts(tmp_path, monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("network access"))
    out = tmp_path / "results"
    summary = audit(out)
    assert summary["text"]["diffs"] == 0 and summary["text"]["passed"] == 406
    assert summary["file_integrity_byte_identical"] and summary["file"]["passed"] == 35
    assert len((out / "comparison.tsv").read_text().splitlines()) == 1089


def test_bookstore_disagreement(team, fake, monkeypatch):
    admin, user, factory = team

    def answer(api, data):
        assert "仅本地" not in str(data)
        return {
            "choices": [{"message": {"content": "新港店装修，恢复时间待定。明天可正常到店。"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }

    monkeypatch.setattr(text, "send", answer)
    row = {
        **json.loads(BODY["dataset"]),
        "prompt": "写门店通知",
        "input": {"新港店": "装修，恢复时间未定"},
        "expected": {"contains": ["新港店", "待定"], "excludes": ["明天开门", "仅本地"]},
    }
    spec = dict(
        BODY,
        grader="rules",
        dataset=encode(row),
        risks=[],
        apis=["one"],
        target="prompt",
        original="简述店况",
        candidate="给顾客写通知",
    )
    preview = admin.post(AUTO + "preview", json=spec).json()
    start = admin.post(
        AUTO + "runs",
        json={
            "plan_ids": preview["plan_ids"],
            "seals": preview["seals"],
            "access_token": LIVE,
            "approve_budget": preview["budget"],
        },
    )
    assert start.status_code == 202 and worker.work_once(factory) == "completed"
    frozen = admin.get(RUN + "/export").content
    url = "/api/evaluations/reviews/1"
    path = "/api/evaluations/assessments/1"
    export = url + "/export"
    assert user.post(export, json={}).status_code == 404
    assert grant(admin, "reviewer").status_code == 200
    first = user.post(path, json={}).json()
    assert first["passed"]
    verdict = {
        "subject_sha": first["subject_sha"],
        "rubric": "不得编造日期",
        "passed": False,
        "reason": "虚构明日营业",
    }
    assert (
        user.post(path, json={"trial_id": first["trial_id"], "verdict": verdict}).status_code == 200
    )
    meta = user.post(url, json={}).json()
    vote = {
        "binding": meta["binding"],
        "decision": "hold",
        "reason": "需确认开店日期",
        "revision": 0,
    }
    assert user.post(url, json=vote).status_code == 200
    detail = user.post(export, json={})
    assert detail.status_code == 200, detail.text
    assert "仅本地" not in detail.text and "虚构明日营业" in detail.text
    snapshot = detail.json()
    assert snapshot["version"] == 2 and snapshot["updated_at"]
    assert snapshot["decisions"][0]["reason"] == vote["reason"]
    with factory() as db:
        trial = db.query(m.EvaluationTrial).filter_by(variant="V1", repeat=1).one()
        t = trial.detail
        assert first["trial_id"] == t["trial_id"]
        assert snapshot["ratings"][0]["offline_subject_sha"] == fingerprint(
            [trial.contract, t["trace"], t["answer"], t["final_reply"]]
        )
        assert snapshot["result_sha"] == db.query(m.EvaluationPlan).one().result_sha
    assert admin.get(RUN + "/export").content == frozen
    assert grant(admin, "viewer").status_code == 200
    assert user.post(export, json={}).status_code == 403
    public = user.get(RUN + "/export?reviews=true")
    assert public.status_code == 200
    assert all(
        x not in public.text
        for x in ("仅本地", "虚构明日营业", "编造日期", "member", "需确认开店日期")
    )
    summary = public.json()["report"]["assessments"]
    assert user.get(RUN).json()["assessments"] == summary
    assert summary["human"]["disagreements"] == 1 and summary["human"]["reviews"] == 1
    assert summary["review_snapshot"]["snapshot_sha"] == snapshot["snapshot_sha"]
    assert summary["review_snapshot"]["approval"]["decision"] == "hold"
    assert public.json()["trials"][0]["passed"]
    assert grant(admin, "reviewer").status_code == 200
    monkeypatch.setenv("LOOPFORGE_EVAL_REVIEWERS", '{"member":{"token":"abc123","projects":[1]}}')
    assert user.post(export, json={}).status_code == 403
    assert user.post(export, json={"token": "abc123"}).json() == snapshot
    with factory() as db:
        rating = db.query(m.TrialAssessment).one()
        rating.assessment = {**rating.assessment, "reviewer": "wrong"}
        db.commit()
    assert user.get(RUN).status_code == 409
    assert user.post(export, json={"token": "abc123"}).status_code == 409
