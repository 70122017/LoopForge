"""Paired field evidence and the two historical Merge input previews, all offline."""

import asyncio
import json

import pytest

from packages.benchmark import print_fields
from packages.evaluation.graders import Grader
from packages.optimizers.skillopt_fields import FieldIndex, scope_summary
from packages.optimizers.skillopt_probes import Question, delta


def index_for(kind, expected, before):
    grader = Grader(kind=kind)
    cases = [Question(f"D{i}", f"q{i}", v) for i, v in enumerate(expected, 1)]
    index = FieldIndex(grader, cases, before)

    def change(*answers):
        return index.changes(answers, delta(grader, cases, before, answers))

    return index, change


def test_structure_types_partial_repairs_and_new_losses():
    ref = '{"a/#~":[1,true],"b":"ok"}'
    index, change = index_for("json", [ref, '{"x":1}', '{"y":1}'], ["oops", '{"x":1}', "{}"])
    a = change('{"a/#~":[1,1],"b":"bad"}', '{"x":1,"extra":0}', "{}")
    b = change('{"a/#~":[0,true],"b":"ok"}', '{"x":0}', "{}")
    assert a["fields"]["/a~1~2~0/0"]["fixed"] == ["D1"]
    assert not a["fields"]["/a~1~2~0/1"]["fixed"]
    assert "/a~1~2~0" not in a["fields"] and "$" not in a["fields"]
    assert a["fields"]["#json"]["fixed"] == ["D1"]
    assert a["fields"]["#keys"]["regressed"] == ["D2"]
    assert a["regressed"] == b["regressed"] == ["D2"]
    report = index.summary([a, b])
    assert report["fields"]["/x"]["total"] == 1
    assert report["never_fixed"] == {
        "whole": ["D1", "D3"],
        "fields": {"#keys": ["D3"], "/y": ["D3"]},
    }
    assert set(report["examples"]) == {"D1", "D2", "D3"}


def test_rules_and_whole_only_graders():
    index, change = index_for("rules", ['{"contains":["abc","!"],"max_length":4}'], ["a"])
    trial = change("abcde")
    assert trial["fields"]["contains[0]"]["fixed"] == ["D1"]
    assert trial["fields"]["max_length[0]"]["regressed"] == ["D1"]
    assert index.summary([trial])["never_fixed"]["fields"] == {"contains[1]": ["D1"]}
    for kind in ("exact", "numeric"):
        index, change = index_for(kind, ["1", "2"], ["0", "0"])
        report = index.summary([change("1", "0")])
        assert report["never_fixed"] == {"whole": ["D2"], "fields": {}}


def test_missing_reused_and_unchanged_do_not_inflate_evidence():
    index, change = index_for("json", ['{"a":1}'], ['{"a":0}'])
    rows = [
        (1, {"status": "no_draft"}),
        (2, {"status": "unchanged"}),
        (3, {"status": "protected_text_changed"}),
    ]
    indexes = {"development": index}
    empty = scope_summary("all", rows, indexes)
    assert empty["development"]["never_fixed"] is None
    assert empty["unmeasured"] == [1, 3] and not empty["distinct_tested_changes"]
    for status in ["measured", "reused"]:
        rows.append(
            (
                len(rows) + 1,
                {"status": status, "draft": "X", "changes": {"development": change('{"a":0}')}},
            )
        )
    all_rows = scope_summary("all", rows, indexes)
    assert all_rows["distinct_tested_changes"] == 1
    assert all_rows["development"]["never_fixed"]["fields"] == {"/a": ["D1"]}
    assert scope_summary("success", rows[-1:], indexes)["distinct_tested_changes"] == 1


def test_archived_merge_inputs(tmp_path):
    pytest.importorskip("skillopt")
    report = asyncio.run(print_fields.audit(tmp_path))
    assert report["matched"] == 847 and report["new_requests"] == 0
    assert [p["summary"]["scope"] for p in report["previews"]] == [
        "failure",
        "all",
        "failure",
        "success",
        "all",
    ]
    assert [len(p["ids"]) for p in report["previews"]] == [12, 16, 4, 7, 11]
    first, second = report["steps"]
    assert first["summary"]["development"]["never_fixed"]["fields"]["/复核"] == ["D17"]
    assert len(first["trials"][-1]["changes"]["fields"]["/复核"]["regressed"]) == 6
    left = second["summary"]["development"]["never_fixed"]
    assert left["fields"]["/复核"] == ["D3", "D17", "D21", "D23"]
    assert "D12" in left["whole"] and not any("D12" in ids for ids in left["fields"].values())
    assert "D12" in second["trials"][-1]["changes"]["fixed"]
    for i in (5, 9):
        change = second["trials"][i - 1]["changes"]
        assert change["fixed"] == change["fields"]["/优先"]["fixed"] == ["D2", "D7"]
        assert change["fields"]["/复核"] == {"fixed": [], "regressed": []}
    assert second["trials"][7]["changes"]["fields"]["/复核"] == {
        "fixed": ["D9", "D12"],
        "regressed": ["D11"],
    }
    assert report == json.loads((print_fields.ARCHIVE / "summary.json").read_text())
    print_fields.export(report, tmp_path / "export")
    assert (tmp_path / "export/fields.tsv").read_bytes() == (
        print_fields.ARCHIVE / "fields.tsv"
    ).read_bytes()
