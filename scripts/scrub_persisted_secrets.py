#!/usr/bin/env python3
"""Remove legacy plaintext credentials from LoopForge's local SQLite JSON.

The command is a dry run unless ``--apply`` is supplied. Applying a cleanup
creates a timestamped ``*.db`` backup next to the database, removes sensitive
fields from that backup, and then updates the live database. It reports counts
only and never prints configuration values.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3

from packages.loop_core.sensitive_config import scrub_sensitive_config


@dataclass
class ScrubSummary:
    records: int = 0
    fields: int = 0
    invalid_json_records: int = 0

    def add(self, other: "ScrubSummary") -> None:
        self.records += other.records
        self.fields += other.fields
        self.invalid_json_records += other.invalid_json_records


_JSON_COLUMNS = (
    ("runs", "id", "run_config"),
    ("projects", "id", "adapter_config"),
    ("projects", "id", "target_model_config"),
)


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def scan_or_scrub(
    connection: sqlite3.Connection,
    *,
    apply_changes: bool,
) -> ScrubSummary:
    """Count or remove sensitive keys from known JSON configuration columns."""

    total = ScrubSummary()
    for table, identifier, column in _JSON_COLUMNS:
        if not _table_exists(connection, table):
            continue
        summary = ScrubSummary()
        rows = connection.execute(
            f"SELECT {identifier}, {column} FROM {table} WHERE {column} IS NOT NULL"
        ).fetchall()
        for record_id, serialized in rows:
            try:
                config = json.loads(serialized) if isinstance(serialized, str) else serialized
            except (TypeError, json.JSONDecodeError):
                summary.invalid_json_records += 1
                continue
            scrubbed, removed = scrub_sensitive_config(config)
            if removed == 0:
                continue
            summary.records += 1
            summary.fields += removed
            if apply_changes:
                connection.execute(
                    f"UPDATE {table} SET {column} = ? WHERE {identifier} = ?",
                    (json.dumps(scrubbed, ensure_ascii=False), record_id),
                )
        total.add(summary)
    if apply_changes:
        connection.commit()
    return total


def _connect(path: Path, *, read_only: bool) -> sqlite3.Connection:
    mode = "ro" if read_only else "rw"
    return sqlite3.connect(f"file:{path.resolve()}?mode={mode}", uri=True)


def _backup_database(path: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.stem}-before-secret-scrub-{timestamp}{path.suffix}")
    shutil.copy2(path, backup)
    return backup


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", nargs="?", default="loopforge.db", type=Path)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="create a backup and remove sensitive fields",
    )
    args = parser.parse_args()

    if not args.database.is_file():
        parser.error(f"database does not exist: {args.database}")

    with _connect(args.database, read_only=True) as connection:
        summary = scan_or_scrub(connection, apply_changes=False)

    print(
        "Sensitive configuration audit: "
        f"{summary.records} records, {summary.fields} fields, "
        f"{summary.invalid_json_records} invalid JSON records"
    )
    if not args.apply or summary.fields == 0:
        print("No database changes were made.")
        return 0

    backup = _backup_database(args.database)
    # A rollback copy should preserve all non-secret data, not create another
    # plaintext credential archive on disk.
    with _connect(backup, read_only=False) as connection:
        backup_scrub = scan_or_scrub(connection, apply_changes=True)
    with _connect(args.database, read_only=False) as connection:
        applied = scan_or_scrub(connection, apply_changes=True)
    print(
        f"Removed {applied.fields} sensitive fields from {applied.records} records."
    )
    print(
        f"Sanitized backup created: {backup} "
        f"({backup_scrub.fields} sensitive fields removed)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
