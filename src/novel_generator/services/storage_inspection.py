"""Inspect SQLite book stores without migrations, run changes, or model calls."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3


TABLES = ("projects", "generation_runs", "chapter_drafts", "artifacts")


def inspect_store(database: Path) -> dict:
    path = database.resolve()
    result = {"database": str(path), "exists": path.is_file(), "counts": {}, "error": None}
    if not result["exists"]:
        result["error"] = "database_missing"
        return result
    try:
        # mode=ro is essential: sqlite3.connect(path) would create a missing file.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as connection:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"projects", "generation_runs"} <= tables:
                result["error"] = "not_application_database"
                return result
            result["counts"] = {
                table: connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                for table in TABLES if table in tables
            }
    except (OSError, sqlite3.Error) as exc:
        # Database errors may include private SQL or text. Report the class only.
        result["error"] = type(exc).__name__
    return result


def inspect_stores(databases: list[Path], *, expect_runs: bool = False) -> tuple[dict, int]:
    stores = [inspect_store(database) for database in databases]
    warnings = []
    active_empty = stores[0]["error"] is None and stores[0]["counts"].get("generation_runs") == 0
    alternatives = [store for store in stores[1:] if store["counts"].get("generation_runs", 0)]
    if active_empty and alternatives:
        warnings.append("The first store has no runs, but another supplied store does. Check deployment mounts before starting generation.")
    elif active_empty and expect_runs:
        warnings.append("The first store has no saved runs. Verify its path and deployment mounts before starting generation.")
    code = 1 if any(store["error"] for store in stores) else 2 if warnings else 0
    return {"stores": stores, "warnings": warnings}, code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, action="append", required=True,
                        help="SQLite file to inspect; repeat to compare stores, active store first.")
    parser.add_argument("--expect-runs", action="store_true", help="Return a warning exit code if the first store has no runs.")
    args = parser.parse_args()
    report, code = inspect_stores(args.database, expect_runs=args.expect_runs)
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
