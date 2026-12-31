"""P0 is a fixed-input data check. Do not invoke any trainer or evaluator."""

import gzip
import json

import pytest

from packages.benchmark import epoch_coverage as audit


@pytest.fixture(scope="module")
def report():
    report = audit.audit()
    assert audit.canonical(report) == audit.canonical(json.loads(audit.REPORT.read_text()))
    return report["tasks"]


@pytest.mark.parametrize("name", ["course", "print"])
def test_only_d_and_v_match_source(name, report):
    from packages.benchmark import epoch_cases as source

    rows = report[name]["cases"]
    groups, build = (
        (source.COURSE, source.course) if name == "course" else (source.PRINT, source.printing)
    )
    assert len(rows) == 32
    for i, (template, codes) in enumerate(groups[:8]):
        for j, code in enumerate(codes.split(), 1):
            fields, ref = build(code)
            key = f"D{4 * i + j:02}" if i < 5 else f"V{4 * (i - 5) + j:02}"
            assert rows[key]["family"] == f"{name}-{i}"
            assert rows[key]["question"] == template.format(source.render(name, i, fields))
            assert audit.canonical(rows[key]["reference"]) == audit.canonical(ref)


def test_course_counter_and_confounding(report):
    course = report["course"]
    r = course["rules"]
    assert course["literal_conflicts"]["V"] == ["V01", "V02", "V11"]
    assert r["仅剩保留席时一律录取"]["D"]["single_input_pairs"] == [["D03", "D02", "资格"]]
    assert r["仅剩保留席时一律录取"]["V"]["single_input_pairs"] == []
    assert r["只复核已进入录取或候补的免修生"]["D"]["counter"] == ["D03", "D19"]
    assert r["只复核已进入录取或候补的免修生"]["V"]["counter"] == []
    assert r["录取都发通知"]["V"]["counter"] == []
    assert r["候补都发通知"]["V"]["counter"] == ["V01", "V11"]


def test_print_no_rounding_control(report):
    data = report["print"]
    r = data["rules"]
    assert r["发生补印就复核"]["D"]["counter"] == ["D03"]
    assert r["未撤单时仅净缺陷触发复核"]["V"]["counter"] == ["V09"]
    for split in ("D", "V"):
        assert not r["未撤单时，有净缺陷或整包补印就复核"][split]["counter"]
        empty = r["无净缺陷且整包刚好补足也复核"][split]
        assert not empty["consistent"] and not empty["counter"]
    assert data["cases"]["D03"]["original_matches"]["复核"] == 18
    assert data["cases"]["V09"]["original_unanimous"]["补印"] == 2
    assert data["cases"]["V09"]["reference"]["补印"] == 5


def test_reject_mislabeled_reference_and_shifted_request():
    with gzip.open(audit.BASE / audit.ARCHIVES[0] / "receipts.json.gz") as f:
        record = json.load(f)
    rows = audit.extract(record, "print")
    rows["D01"]["expected_answer"] = "{}"
    with pytest.raises(ValueError, match="reference drift"):
        audit.summarize("print", rows, {})
    rows["D01"]["question"] = rows["D02"]["question"]
    with pytest.raises(ValueError, match="wrong original request"):
        list(audit.original_outputs(record, "print", rows))


def test_disjoint_families_and_sealed_exclusion():
    with gzip.open(audit.BASE / audit.ARCHIVES[-1] / "receipts.json.gz") as f:
        record = json.load(f)
    task = record["plan"]["tasks"]["course"]
    task["cases"] = audit.extract(record, "course")
    assert len(audit.extract(record, "course")) == 32
    task["cases"]["V01"]["family_id"] = task["cases"]["D01"]["family_id"]
    with pytest.raises(ValueError, match="family reused"):
        audit.extract(record, "course")
