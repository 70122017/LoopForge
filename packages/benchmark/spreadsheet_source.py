"""Materialize only the training workbooks pinned by SkillOpt's public manifest."""

import io
import json
import re
import tarfile
from pathlib import Path, PurePosixPath

from packages.benchmark.materials import digest, unique_object
from packages.optimizers import skillopt_runtime

REVISION = "ab0b742b0fc95b946f212d80ac7771b5531272e4"
ARCHIVE_SHA256 = "10ef893dd29cb13ab97143ea787e68cdc9574a13873ab9a54e50b31dc03fc949"
_MANIFEST_SHA256 = "51f1b431696eb26b338dc75f9c03ea6919e1cf93b4a077fd28e6451855fb1fc7"
_TRAIN_SHA256 = "e46cf20e900250d0efd2e1a11d22d34a05f9352e3c5b5faa43eccf7592c69694"
_NAME = "spreadsheetbench_verified_400"
DEFAULT_ARCHIVE = (
    skillopt_runtime.ARCHIVE.parent / "spreadsheetbench" / REVISION / f"{_NAME}.tar.gz"
)


def _read_training(blob: bytes, identities: list[dict]) -> tuple[list[dict], dict[str, bytes]]:
    folders = {}
    for entry in identities:
        uid = entry["id"]
        if (
            not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", uid)
            or entry["spreadsheet_path"] != f"spreadsheet/{uid}"
        ):
            raise ValueError("invalid training identity")
        folders[uid] = set()
    if len(folders) != len(identities):
        raise ValueError("duplicate training identity")
    rows, files = {}, {}
    index_seen = False
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r|gz") as tar:
        for member in tar:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name:
                raise ValueError("unsafe archive path")
            if path.as_posix() == f"{_NAME}/dataset.json":
                if index_seen or not member.isfile():
                    raise ValueError("invalid task list")
                index_seen = True
                # The archive has one shared JSON index. Only training IDs
                # authorize extraction of their associated workbook files.
                for row in json.load(tar.extractfile(member), object_pairs_hook=unique_object):
                    uid = str(row["id"])
                    if uid in folders:
                        if uid in rows:
                            raise ValueError("duplicate task")
                        rows[uid] = {**row, "id": uid}
            elif (
                len(path.parts) == 4
                and path.parts[:2] == (_NAME, "spreadsheet")
                and path.parts[2] in folders
                and path.suffix == ".xlsx"
            ):
                key = path.relative_to(_NAME).as_posix()
                if not member.isfile() or key in files:
                    raise ValueError("invalid workbook member")
                folders[path.parts[2]].add(path.name)
                files[key] = tar.extractfile(member).read()
    for entry in identities:
        uid = entry["id"]
        row = rows.get(uid, {})
        if any(row.get(k) != v for k, v in entry.items()) or not all(
            isinstance(row.get(k), str) and row[k].strip()
            for k in ("instruction", "answer_position")
        ):
            raise ValueError(f"training task mismatch {uid}")
        if folders[uid] not in (
            {"initial.xlsx", "golden.xlsx"},
            {f"1_{uid}_init.xlsx", f"1_{uid}_golden.xlsx"},
        ):
            raise ValueError(f"invalid workbook pair {uid}")
    return [rows[entry["id"]] for entry in identities], files


def prepare(archive: Path, checkout: Path, root: Path) -> list[dict]:
    """Verify the upstream package and release before writing a fresh local train directory."""
    if root.exists() or root.is_symlink():
        raise FileExistsError(root)
    blob = archive.read_bytes()
    if digest(blob) != ARCHIVE_SHA256:
        raise ValueError("SpreadsheetBench archive checksum mismatch")
    base = checkout / "data/spreadsheetbench_id_split"
    manifest = (base / "split_manifest.json").read_bytes()
    train = (base / "train/items.json").read_bytes()
    if digest(manifest) != _MANIFEST_SHA256 or digest(train) != _TRAIN_SHA256:
        raise ValueError("SkillOpt training manifest checksum mismatch")
    meta = json.loads(manifest)
    if meta["source_revision"] != REVISION or meta["source_file"] != DEFAULT_ARCHIVE.name:
        raise ValueError("unexpected SpreadsheetBench release")
    rows, files = _read_training(blob, json.loads(train))
    metadata = json.dumps(rows, ensure_ascii=False, indent=2).encode()
    provenance = {
        "skillopt_revision": skillopt_runtime.REVISION,
        "source_url": meta["source_url"],
        "source_revision": REVISION,
        "source_file": meta["source_file"],
        "archive_sha256": ARCHIVE_SHA256,
        "archive_bytes": len(blob),
        "manifest_sha256": _MANIFEST_SHA256,
        "train_sha256": _TRAIN_SHA256,
        "split": "train",
        "tasks": len(rows),
        "items_sha256": digest(metadata),
        "files": {key: digest(content) for key, content in files.items()},
    }
    root.mkdir(parents=True)
    for key, content in files.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (root / "items.json").write_bytes(metadata)
    (root / "provenance.json").write_text(json.dumps(provenance, indent=2, sort_keys=True))
    return rows
