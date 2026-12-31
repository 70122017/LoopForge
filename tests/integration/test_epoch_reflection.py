"""No API, new completions, patch generation or held-out evaluation."""

import json

import pytest

from packages.benchmark import epoch_reflection as audit
from packages.benchmark.finqa_g02_search import StopSearch

pytest.importorskip("skillopt")


@pytest.fixture(scope="module")
def history():
    return audit.training_only(audit.ARCHIVES[-1])


def test_training_audit_only_and_unchanged_gates():
    expected = json.loads(audit.REPORT.read_text())
    reports = {}
    for folder in audit.ARCHIVES:
        record = audit.training_only(folder)
        for name, group in record["results"].items():
            assert set(group) == {"search"}
            assert all(key.startswith(("D", "V")) for key in record["plan"]["tasks"][name]["cases"])
        reference = expected["archives"][folder.name]
        views = {
            key: {int(i): x for i, x in rows.items()} for key, rows in reference["views"].items()
        }
        reports[folder.name] = audit.analyze(record, views)
        assert reports[folder.name]["proposals"] == reference["proposals"]
        assert (
            reports[folder.name]["same_request_changed_correctness"]
            == reference["same_request_changed_correctness"]
        )
    assert audit.summary(reports) == expected["summary"]
    assert expected["summary"]["both_up"]["validation_loss"] == 32


def test_same_request_and_later_feedback(history):
    report = json.loads(audit.REPORT.read_text())["archives"]["epoch-pairs"]
    p = report["proposals"]["print-41-C-4-slow"]
    assert p["accepted"] and not p["validation_loss"]
    assert p["next_failure"] == ["D03"] and p["still_lost_at_end"] == {"D03": ["复核"]}
    assert report["same_request_changed_correctness"]["print-41-C-4-slow"] == []
    views = report["views"]["print.41-C"]
    assert "D03" in views["4"]["success"] and "D03" in views["5"]["failure"]
    run = history["results"]["print"]["search"]["41-C"]
    assert run["versions"]["1"].find("发生补印") >= 0
    assert run["versions"]["2"].find("发生补印") >= 0
    assert audit.digest(run["versions"]["5"]) == run["receipts"][247]["system_sha"]


def test_official_sar_prompt_boundary_before_model(history, tmp_path, monkeypatch):
    from skillopt.gradient import reflect
    from skillopt.optimizer import appendix

    from packages.optimizers.skillopt_worker import TEMPLATES

    case = history["plan"]["tasks"]["print"]["cases"]["D03"]
    run = history["results"]["print"]["search"]["41-C"]
    row = run["receipts"][247]
    assert row["case"] == "D03"
    skill = run["versions"]["5"]
    assert appendix.inject_empty_appendix_field(skill) != skill
    directory = tmp_path / "2"
    directory.mkdir()
    (directory / "conversation.json").write_text(
        json.dumps(
            [
                {"role": "user", "content": case["question"]},
                {"role": "assistant", "content": row["content"]},
            ]
        )
    )

    class StopBeforeModel(BaseException):
        pass

    def capture(**kwargs):
        raise StopBeforeModel(kwargs)

    monkeypatch.setattr(reflect, "chat_optimizer", capture)

    def render(enabled):
        with pytest.raises(StopBeforeModel) as exc:
            reflect.run_error_analyst_minibatch(
                skill,
                [
                    {
                        "id": "2",
                        "task_description": case["question"],
                        "reference_text": case["expected_answer"],
                    }
                ],
                str(tmp_path),
                system_prompt=(TEMPLATES / "analyst_error.md").read_text(),
                skill_aware_reflection=enabled,
            )
        return exc.value.args[0]

    old, new = render(False), render(True)
    assert new["user"] == old["user"] and all(
        x in new["user"] for x in (skill, case["expected_answer"], row["content"])
    )
    assert "SKILL_DEFECT" in new["system"] and "EXECUTION_LAPSE" in new["system"]
    assert "EXECUTION_LAPSE" not in old["system"]


def test_retained_only_requires_exact_body(history):
    run = history["results"]["print"]["search"]["41-C"]
    with pytest.raises(StopSearch, match="ambiguous retained"):
        audit.final_checks(
            {**run, "versions": {str(run["retained"]): "changed"}},
            history["plan"]["tasks"]["print"],
        )


def test_print_exception_coverage_and_initial_misclassification():
    report = json.loads(audit.REPORT.read_text())["archives"]
    first = []
    for folder in audit.ARCHIVES:
        record = audit.training_only(folder)
        p = record["plan"]["tasks"]["print"]
        assert "存在缺陷或发生补印就复核" in p["seed"]
        refs = {i: json.loads(c["expected_answer"]) for i, c in p["cases"].items()}
        reprints = {i: x["复核"] for i, x in refs.items() if x["动作"] == "补印"}
        assert [i for i, v in reprints.items() if not v] == ["D03"]
        assert sum(i.startswith("D") for i in reprints) == 8
        assert sum(i.startswith("V") for i in reprints) == 5
        evidence = audit.epoch_mechanisms.inspect_training(record)["proposals"]
        for key, row in report[folder.name]["proposals"].items():
            if key.startswith("print-") and key.endswith("-1-ordinary"):
                assert row["accepted"]
                assert "D03" in report[folder.name]["views"]["print." + key[6:10]]["1"]["success"]
                if "复核" in evidence[key]["dev_lost"].get("3", []):
                    first.append(row["still_lost_at_end"].get("D03", []))
    assert len(first) == 9
    assert sum("复核" in lost for lost in first) == 7
