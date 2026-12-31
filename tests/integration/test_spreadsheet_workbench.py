"""Exercise the same offline worker entry used by workbook evaluation jobs."""

import json
from collections import Counter

import pytest

from packages.benchmark.materials import digest
from packages.benchmark.spreadsheet_delivery import review_workbooks
from packages.benchmark.spreadsheet_examples import EXAMPLES
from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE
from scripts import spreadsheet_iteration as sheets


@pytest.mark.parametrize("ids", [[], ["31011", "31011"], ["../31011"], ["9999"], [31011]])
def test_only_declared_workbook_tasks(tmp_path, ids):
    root = tmp_path / "result"
    with pytest.raises(ValueError):
        sheets.run_workbooks(root, ids)
    assert not root.exists()


@pytest.mark.skipif(not DEFAULT_ARCHIVE.is_file(), reason="public train cache unavailable")
def test_offline_workbook_task(tmp_path):
    catalog = sheets.workbook_catalog()
    assert len(catalog) == len(EXAMPLES) == 12
    ids = ["31011", "379-36", "42354"]
    source = {row["id"]: row for row in catalog}
    assert source.keys() == EXAMPLES.keys()
    bodies = sheets.workbook_variants()
    root = tmp_path / "run"
    events = []
    rows = sheets.run_workbooks(root, ids, on_check=lambda: events.append("checking"))
    assert events == ["checking"]
    assert Counter((r["id"], r["variant"]) for r in rows) == Counter(
        (uid, variant) for uid in ids for variant in ("V1", "V2")
    )
    for row in rows:
        task = source[row["id"]]
        assert row["body_sha"] == digest(bodies[row["variant"]].encode())
        assert row["script_sha"] == task["script_sha"][row["variant"]]
        assert row["rules_sha"] == task["rules_sha"]
        if row["id"] == "31011":
            assert row["changes"] == [{"sheet": "Sheet1", "cell": "D6", "value": 120}]
        if row["id"] == "379-36":
            assert row["changes"] == []
        assert row["input_sha"] == task["input_sha"]
        assert row["answer_sha"] == task["answer_sha"]
        assert row["output_sha"] == digest((root / row["file"]).read_bytes())
        assert row["official_ok"] is (row["variant"] == "V2")
        assert row["protected_ok"]
        if row["variant"] == "V1":
            assert row["output_sha"] == row["input_sha"]
        if row["id"] == "379-36":
            assert row["formula"]["status"] == "not_applicable"
            assert row["format"]["requirements"]["status"] == (
                "pass" if row["variant"] == "V2" else "fail"
            )
        elif row["variant"] == "V2":
            assert row["formula"]["reason"] == "formula_missing"
            assert row["formula"]["probe"]["status"] in {"unverified", "fail"}
    assert not list(root.rglob("frozen.json"))
    assert json.loads((root / "data/split/test/items.json").read_bytes()) == []
    requests = [json.loads(line) for line in (root / "requests.jsonl").read_text().splitlines()]
    assert len(requests) == len(rows)
    for call, row in zip(requests, rows, strict=True):
        assert call["stage"] == "target" and call["tasks"] == [row["id"]]
        assert call["messages"][0]["content"].endswith(bodies[row["variant"]].strip())
        assert not call["cell_feedback"] and not call["verification"]
    with pytest.raises(FileExistsError):
        sheets.run_workbooks(root, ids)
    receipt = root / "workbooks.json"
    original = json.loads(receipt.read_bytes())
    receipt.write_text(json.dumps(original[:-1]))
    with pytest.raises(ValueError, match="incomplete workbook"):
        review_workbooks(root, ids)
    receipt.write_text(json.dumps(original))
    (root / rows[0]["file"]).write_bytes((root / rows[1]["file"]).read_bytes())
    with pytest.raises(ValueError, match="inconsistent workbook"):
        review_workbooks(root, ids)
