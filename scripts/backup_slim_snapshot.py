#!/usr/bin/env python3
"""Create a filtered SQLite backup excluding named tables (schema retained, data omitted).

Usage: backup_slim_snapshot.py <source> <destination> [table1 table2 ...]

Tables listed after the destination are copied as empty (schema only). All other
tables are copied with full data. The goal is to produce a compact snapshot for
off-site backup when the full DB exceeds hosting limits (e.g. GitHub 100 MiB).
"""
import os
import sqlite3
import sys
from pathlib import Path


def slim_snapshot(source: str, destination: str, exclude: set[str]) -> None:
    dst_path = Path(destination)
    tmp_path = dst_path.with_name(dst_path.name + ".slim.tmp")
    try:
        with sqlite3.connect(f"file:{Path(source)}?mode=ro", uri=True, timeout=10) as src:
            with sqlite3.connect(tmp_path) as dst:
                # Copy everything first (schema + data for all tables)
                src.backup(dst)
                # Drop triggers on excluded tables (immutability guards would block DELETE)
                triggers = dst.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN (%s)"
                    % ",".join("?" * len(exclude)),
                    list(exclude),
                ).fetchall()
                for (trigger_name,) in triggers:
                    dst.execute(f'DROP TRIGGER IF EXISTS "{trigger_name}"')
                # Drop data for excluded tables
                for table in exclude:
                    try:
                        dst.execute(f'DELETE FROM "{table}"')
                    except sqlite3.OperationalError:
                        pass
                if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Slim backup integrity check failed")
            dst.close()
        src.close()
        # VACUUM outside the transaction to reclaim space from deleted rows
        with sqlite3.connect(tmp_path) as v:
            v.execute("VACUUM")
        with tmp_path.open("rb") as f:
            os.fsync(f.fileno())
        tmp_path.replace(dst_path)
    finally:
        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit("Usage: backup_slim_snapshot.py <source> <destination> [table ...]")
    slim_snapshot(sys.argv[1], sys.argv[2], set(sys.argv[3:]))
