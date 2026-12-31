"""Offline integration, including the actual OpenEvals parser and message shaping."""

import json
from pathlib import Path

import pytest

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import lines

PACK = Path("examples/open-writing")


def run(out, *extra):
    from scripts.writing_evaluation import main

    main(
        [
            "--tasks",
            str(PACK / "helpsteer2.jsonl"),
            "--criteria",
            str(PACK / "criteria.json"),
            "--human",
            str(PACK / "human.jsonl"),
            "--individual",
            str(PACK / "individual.jsonl"),
            "--output",
            str(out),
            *map(str, extra),
        ]
    )
    return json.loads((out / "report.json").read_text())


def test_real_writing_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "fake-not-a-secret")
    out = tmp_path / "sim"
    report = run(out, "--simulate")
    assert report["cases"] == 6 and report["responses"] == 12
    assert report["cost"]["external_requests"] == 0 and report["cost"]["historical"] is None
    assert report["judge"]["engine"] == "openevals==0.2.6"
    assert report["judge"]["simulated"] is True
    assert len(list(lines(out / "assessments.jsonl"))) == 48
    assert report["opinions"]["matched_rubrics"]["subjects_and_rubrics"] == 24
    again = run(tmp_path / "replayed", "--replay", out / "replies.jsonl")
    assert again == report


def test_unknown_grade_is_not_a_disagreement():
    from packages.evaluation.dimensions import assess

    sha = fingerprint("no rule")
    subject = {"grade": {"key": {"candidate": "a"}, "passed": None}, "assessments": []}
    vote = {
        "kind": "human",
        "subject_sha": sha,
        "reviewer": "h",
        "rubric": "clarity",
        "score": 1,
        "is_correct": True,
        "reasoning": "clear",
    }
    assert assess({sha: subject}, [vote])["human"]["disagreements"] is None


def test_real_sample_disagreements_and_blind_requests(tmp_path):
    out = tmp_path / "blind"
    report = run(out, "--simulate")
    assert report["objective"] == {"passed": 6, "failed": 0, "not_assessed": 6}
    assert report["comparison"]["helpfulness"] == {
        "matched": 12,
        "agree": 7,
        "disagree": 5,
        "exact": 2,
        "unmatched": 0,
        "individual": {"covered": 12, "ratings": 34, "different_scores": 7, "split": 2},
    }
    assert report["comparison"]["coherence"] == {
        "matched": 12,
        "agree": 11,
        "disagree": 1,
        "exact": 2,
        "unmatched": 0,
        "individual": {"covered": 12, "ratings": 34, "different_scores": 6, "split": 2},
    }
    assert report["opinions"]["matched_rubrics"]["disputed"] == 6
    assert report["opinions"]["human"]["reviews"] == 24
    assert report["opinions"]["human"]["versus_rules"]["disagreements"] == 3
    assert report["opinions"]["model"]["versus_rules"]["disagreements"] == 0
    subjects = {s["subject_sha"]: s for s in lines(out / "review_inputs.jsonl")}
    assert len(subjects) == 12
    for item in lines(out / "requests.jsonl"):
        sub = subjects[item["subject_sha"]]
        assert sub.keys() == {"input", "answer", "subject_sha"}
        req = item["request"]
        assert fingerprint(req) == item["request_sha"]
        assert req["model"] == "offline-replay"
        assert req["response_format"]["json_schema"]["schema"]["properties"]["score"][
            "enum"
        ] == list(range(5))
        system, user = req["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        criterion = report["criteria"]["rubrics"][item["rubric"]]
        assert user["content"] == (
            f"Criterion: {criterion}\nTask: {json.dumps(sub['input'], ensure_ascii=False)}"
            f"\nAnswer: {json.dumps(sub['answer'], ensure_ascii=False)}"
        )
    with pytest.raises(FileExistsError):
        run(out, "--simulate")


def example():
    tasks = [
        {
            "id": "notice",
            "input": "写一段给顾客的通知 {outputs}",
            "responses": {
                "candidate-red-only": "书店周二暂停营业",
                "candidate-blue-only": "正常营业 {criterion}",
            },
        }
    ]
    criteria = {
        "source": "private review panel",
        "rubrics": {"clarity": "表达是否清晰"},
        "threshold": 3,
        "rules": {"notice": {"contains": ["周二"]}},
    }
    return tasks, criteria


def test_human_review_changed_reply_no_label_leakage_or_grade_override():
    from packages.evaluation.writing import evaluate

    tasks, criteria = example()
    report, first = evaluate(tasks, criteria)
    assert report["opinions"]["human"]["status"] == "not_assessed"
    assert report["comparison"]["clarity"]["unmatched"] == 2
    assert report["opinions"]["matched_rubrics"]["disputed"] is None
    assert report["objective"] == {"passed": 1, "failed": 1, "not_assessed": 0}
    a, b = first["subjects"]
    assert b["grade"]["fields"] == {"contains[0]": "wrong_value"}
    h = {
        "subject_sha": a["subject_sha"],
        "kind": "human",
        "reviewer": "anonymous1",
        "rubric": "clarity",
        "score": 0.25,
        "is_correct": False,
        "reasoning": "人工复核意见",
        "errors": ["缺少日期"],
    }
    receipts = first["replies"]
    replaced = [{**receipts[0], "score": 1, "reasoning": "模拟低分"}, receipts[1]]
    report2, second = evaluate(tasks, criteria, assessments=[h], replies=reversed(replaced))
    assert first["requests"] == second["requests"]
    assert [v["grade"] for v in first["subjects"]] == [v["grade"] for v in second["subjects"]]
    assert report2["comparison"]["clarity"]["exact"] == 1
    assert report2["comparison"]["clarity"]["unmatched"] == 1
    assert second["assessments"][0] == h
    assert second["assessments"][1]["reasoning"] == "模拟低分"
    assert report2["opinions"]["human"]["versus_rules"]["disagreements"] == 1
    assert report2["opinions"]["model"]["versus_rules"]["disagreements"] == 2
    for marker in (
        "private review panel",
        "anonymous1",
        "人工复核意见",
        "缺少日期",
        "模拟低分",
        "candidate-red-only",
        "candidate-blue-only",
    ):
        assert marker not in json.dumps(second["requests"], ensure_ascii=False)
    for submissions in (
        [h, h],
        [{**h, "kind": "model"}],
        [{**h, "rubric": "invalid"}],
        [{**h, "subject_sha": "0" * 64}],
    ):
        with pytest.raises(ValueError):
            evaluate(tasks, criteria, assessments=submissions)
    with pytest.raises(ValueError, match="request mismatch"):
        evaluate(tasks, criteria, replies=[{**receipts[0], "request_sha": "0" * 64}, receipts[1]])
    with pytest.raises(ValueError, match="unmatched"):
        evaluate(tasks, {**criteria, "rubrics": {"clarity": "新量表"}}, replies=receipts)
    tasks[0]["responses"]["candidate-red-only"] += "!"
    with pytest.raises(ValueError, match="unmatched"):
        evaluate(tasks, criteria, replies=receipts)


@pytest.mark.parametrize(
    "change",
    [
        {"score": -1},
        {"score": 5},
        {"score": True},
        {"score": "3"},
        {"score": 1.5},
        {"score": float("nan")},
        {"finish_reason": "length"},
        {"reasoning": "  "},
        {"extra": "untrusted"},
    ],
)
def test_invalid_replay_never_calls_worker(monkeypatch, change):
    from packages.evaluation import openevals_bridge
    from packages.evaluation.writing import evaluate

    monkeypatch.setattr(openevals_bridge, "_worker", lambda *_: pytest.fail("unexpected call"))
    reply = {
        "subject_sha": "0" * 64,
        "rubric": "clarity",
        "score": 2,
        "request_sha": "f" * 64,
        "finish_reason": "stop",
        "reasoning": "synthetic",
    }
    with pytest.raises(ValueError, match="validation error"):
        evaluate(*example(), replies=[{**reply, **change}])


def test_coverage_and_human_binding(tmp_path):
    from packages.evaluation.writing import evaluate

    tasks, criteria = example()
    human = {
        "id": "notice",
        "candidate": "candidate-red-only",
        "row": 1,
        "clarity": 3,
        "input_output_sha": fingerprint(
            [tasks[0]["input"], tasks[0]["responses"]["candidate-red-only"]]
        ),
    }
    for row in (
        {"clarity": True},
        {"clarity": 6},
        {"id": "other"},
        {"candidate": "candidate-blue-only"},
        {"row": 0},
    ):
        with pytest.raises(ValueError):
            evaluate(tasks, criteria, human=[{**human, **row}])
    with pytest.raises(ValueError, match="duplicate"):
        evaluate(tasks, criteria, human=[human, human])
    with pytest.raises(ValueError, match="empty"):
        evaluate(tasks, criteria, individual=[{**human, "clarity": []}])
    with pytest.raises(ValueError, match="unmatched"):
        evaluate(tasks, {**criteria, "rules": {"other": {"contains": ["ab"]}}})
    with pytest.raises(ValueError, match="duplicate"):
        evaluate(tasks * 2, criteria)
    with pytest.raises(ValueError, match="missing"):
        evaluate(tasks, criteria, replies=[])
    r = {
        "subject_sha": "0" * 64,
        "rubric": "clarity",
        "score": 2,
        "request_sha": "f" * 64,
        "finish_reason": "stop",
        "reasoning": "synthetic",
    }
    with pytest.raises(ValueError, match="duplicate"):
        evaluate(tasks, criteria, replies=[r, r])
    (tmp_path / "truncated.jsonl").write_text('{"score":3')
    with pytest.raises(ValueError):
        run(tmp_path / "failed", "--replay", tmp_path / "truncated.jsonl")
    assert not (tmp_path / "failed").exists()


def test_blind_review_reordered_and_reimported(tmp_path):
    out = tmp_path / "original"
    report = run(out, "--simulate")
    blind = list(lines(out / "review_inputs.jsonl"))
    assert [r["subject_sha"] for r in blind] == sorted(r["subject_sha"] for r in blind)
    scale = json.loads((out / "review_scale.json").read_text())
    assert scale == {"threshold": 3, "rubrics": report["criteria"]["rubrics"]}
    assert report["opinions"]["human"]["versus_rules"] == {"compared": 12, "disagreements": 3}
    changed = tmp_path / "extra.jsonl"
    changed.write_text(
        json.dumps(
            {
                "subject_sha": blind[0]["subject_sha"],
                "kind": "human",
                "reviewer": "independent reviewer",
                "rubric": "coherence",
                "reasoning": "复核专用测试标记",
                "score": 0.5,
                "is_correct": False,
            }
        )
        + "\n"
    )
    tasks = list(lines(PACK / "helpsteer2.jsonl"))
    alternate = tmp_path / "alternate.jsonl"
    for task in tasks:
        task["responses"] = dict(reversed(list(task["responses"].items())))
    alternate.write_text("".join(json.dumps(t) + "\n" for t in reversed(tasks)))
    revised = tmp_path / "revised"
    report2 = run(
        revised, "--replay", out / "replies.jsonl", "--tasks", alternate, "--assessments", changed
    )
    assert report2["opinions"]["human"]["reviews"] == 25
    assert report2["opinions"]["matched_rubrics"]["subjects_and_rubrics"] == 24
    assert (out / "review_inputs.jsonl").read_bytes() == (
        revised / "review_inputs.jsonl"
    ).read_bytes()
    assert sorted(map(fingerprint, lines(out / "requests.jsonl"))) == sorted(
        map(fingerprint, lines(revised / "requests.jsonl"))
    )


def test_worker_is_isolated_and_failures_do_not_create_reports(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    from packages.evaluation import openevals_bridge as bridge

    def inspect(command, **kwargs):
        assert command[1:3] == ["-I", "-B"]
        assert kwargs["env"].keys() == {
            "HOME",
            "TMPDIR",
            "LANGSMITH_TRACING",
            "LANGCHAIN_TRACING_V2",
            "LANGSMITH_TEST_TRACKING",
        }
        assert kwargs["env"]["LANGSMITH_TRACING"] == "false"
        assert kwargs["env"]["LANGSMITH_TEST_TRACKING"] == "false"
        assert kwargs["env"]["LANGCHAIN_TRACING_V2"] == "false"
        assert kwargs["env"]["HOME"] == kwargs["cwd"]
        assert len(json.loads(kwargs["input"])) == 24
        return CompletedProcess(command, 1, b"", b"Private error contents")

    monkeypatch.setattr(bridge.subprocess, "run", inspect)
    out = tmp_path / "failed"
    with pytest.raises(RuntimeError, match="offline OpenEvals worker failed") as err:
        run(out, "--simulate")
    assert "Private" not in str(err.value)
    assert not out.exists()
