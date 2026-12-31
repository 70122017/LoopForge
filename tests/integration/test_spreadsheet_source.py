"""Training-only extraction checks. Never fetch test data in the test suite."""

import io
import json
import tarfile
from collections import Counter

import pytest

from packages.benchmark import spreadsheet_source as source
from packages.benchmark.materials import digest
from packages.benchmark.native_reproduction.__main__ import extract


def _row(uid):
    return {
        "id": uid,
        "spreadsheet_path": f"spreadsheet/{uid}",
        "instruction_type": "Cell-Level Manipulation",
    }


def _files(mutation):
    rows = [
        {**_row(uid), "instruction": "Sum these rows", "answer_position": "B2"}
        for uid in (19, "4-5")
    ]
    if mutation == "duplicate id":
        rows.append(dict(rows[0], id="19"))
    elif mutation == "missing task":
        rows.pop()
    elif mutation in {"spreadsheet_path", "instruction_type", "instruction", "answer_position"}:
        rows[0][mutation] = " "
    rows.append({"id": "9", "instruction": "outside training"})
    names = ["19/initial.xlsx", "19/golden.xlsx", "4-5/1_4-5_init.xlsx", "4-5/1_4-5_golden.xlsx"]
    if mutation == "missing pair":
        names.pop()
    elif mutation == "duplicate workbook":
        names.append(names[0])
    elif mutation == "extra workbook":
        names.append("19/2_19_init.xlsx")
    elif mutation == "traversal":
        names.append("19/../../escape.xlsx")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:

        def add(name, payload):
            member = tarfile.TarInfo(f"spreadsheetbench_verified_400/{name}")
            member.size = len(payload)
            if mutation == "symlink" and name.endswith("19/golden.xlsx"):
                member.type = tarfile.SYMTYPE
                member.linkname = "../other"
                member.size = 0
            archive.addfile(member, io.BytesIO(payload))

        if mutation == "duplicate metadata":
            add("dataset.json", b"[]")
        add("dataset.json", json.dumps(rows).encode())
        for name in [*names, "9/initial.xlsx"]:
            add("spreadsheet/" + name, name.encode())
    return buffer.getvalue()


def test_training_subset_and_original_order_only(monkeypatch):
    opened = []
    original = tarfile.TarFile.extractfile

    def observe(self, member):
        opened.append(member.name)
        return original(self, member)

    monkeypatch.setattr(tarfile.TarFile, "extractfile", observe)
    items, files = source._read_training(_files("ok"), [_row("4-5"), _row("19")])
    assert [item["id"] for item in items] == ["4-5", "19"]
    assert len(files) == 4 and len(opened) == 5
    assert all("/9/" not in member for member in opened)
    assert files["spreadsheet/19/golden.xlsx"] == b"19/golden.xlsx"


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate metadata",
        "duplicate id",
        "missing task",
        "spreadsheet_path",
        "instruction_type",
        "instruction",
        "answer_position",
        "missing pair",
        "duplicate workbook",
        "extra workbook",
        "traversal",
        "symlink",
    ],
)
def test_incomplete_or_unsafe_archive_is_rejected(fault):
    with pytest.raises(ValueError):
        source._read_training(_files(fault), [_row("4-5"), _row("19")])


def test_archive_verification_and_no_overwrite(tmp_path):
    archive = tmp_path / "fixture.tar.gz"
    archive.write_bytes(_files("ok"))
    root = tmp_path / "new"
    with pytest.raises(ValueError, match="archive"):
        source.prepare(archive, tmp_path, root)
    assert not root.exists()
    root.mkdir()
    with pytest.raises(FileExistsError):
        source.prepare(archive, tmp_path, root)


@pytest.mark.skipif(not source.DEFAULT_ARCHIVE.is_file(), reason="local public dataset required")
def test_pinned_training_worksheets(tmp_path):
    checkout = extract("skillopt", tmp_path)
    manifest = checkout / "data/spreadsheetbench_id_split/train/items.json"
    expected = json.loads(manifest.read_bytes())
    root = tmp_path / "train"
    items = source.prepare(source.DEFAULT_ARCHIVE, checkout, root)
    assert items == json.loads((root / "items.json").read_bytes())
    assert [i["id"] for i in items] == [i["id"] for i in expected]
    assert Counter(i["instruction_type"] for i in items) == {
        "Cell-Level Manipulation": 53,
        "Sheet-Level Manipulation": 27,
    }
    provenance = json.loads((root / "provenance.json").read_bytes())
    assert provenance["items_sha256"] == digest((root / "items.json").read_bytes())
    paths = list(root.rglob("*.xlsx"))
    assert len(paths) == 160 and len({f.parent for f in paths}) == 80
    assert provenance["files"] == {
        p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in paths
    }
    assert not list(root.rglob("prompt.txt"))
    assert len([row for row in items if row.get("exclude")]) == 1
    manifest.write_text("[]")
    with pytest.raises(ValueError, match="manifest"):
        source.prepare(source.DEFAULT_ARCHIVE, checkout, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()
