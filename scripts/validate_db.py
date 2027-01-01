#!/usr/bin/env python3
"""Safety-gate validator for prebuilt GTFS SQLite databases (schema_version = 1).

Verifies:
- SQLite PRAGMA user_version == 1
- SQLite PRAGMA integrity_check == "ok"
- Required schema_version=1 tables, FTS5 table, and indexes exist
- Core tables are non-empty (stops, routes, trips, stop_times > 0)
- feed_meta contains schema_version == "1" and valid date bounds
- valid_to is not expired (unless --allow-expired is passed)
- FTS5 ASCII search on smoke_test_stop returns at least 1 match
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import gzip
import json
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from unidecode import unidecode

EXPECTED_SCHEMA_VERSION = 1
DEFAULT_MIN_VALID_COORDS_PCT = 90.0
REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_TABLES = {
    "feed_meta",
    "stops",
    "routes",
    "trips",
    "stop_times",
    "calendar",
    "calendar_dates",
    "shapes",
    "transfers",
    "stops_fts",
}

REQUIRED_INDEXES = {
    "idx_stop_times_stop_dep",
    "idx_trips_route",
    "idx_trips_service",
    "idx_stops_parent",
    "idx_stops_geo",
    "idx_calendar_dates_date",
    "idx_transfers_from",
}


@dataclasses.dataclass
class ValidationResult:
    ok: bool
    errors: list[str]
    warnings: list[str]
    stats: dict[str, Any]


def build_fts_query(raw_query: str) -> str:
    """Build a safe FTS5 prefix MATCH expression from an ASCII/Unicode stop query."""
    ascii_query = unidecode(raw_query).lower()
    tokens = re.findall(r"[a-z0-9]+", ascii_query)
    if not tokens:
        return ""
    return " ".join(f"{token}*" for token in tokens)


def _parse_yyyymmdd(value: str | None) -> dt.date | None:
    if not value:
        return None
    text = value.strip()
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return dt.date(int(text[0:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


def _resolve_min_valid_coords_pct(region_id: str | None) -> float:
    """Resolve per-region coordinate validity threshold from config/regions.json (default 90.0%)."""
    if not region_id:
        return DEFAULT_MIN_VALID_COORDS_PCT
    cfg_path = REPO_ROOT / "config" / "regions.json"
    if not cfg_path.exists():
        return DEFAULT_MIN_VALID_COORDS_PCT
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        for reg in cfg.get("regions", []):
            if reg.get("id") == region_id:
                return float(reg.get("min_valid_coords_pct", DEFAULT_MIN_VALID_COORDS_PCT))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return DEFAULT_MIN_VALID_COORDS_PCT


def _validate_sqlite_file(
    sqlite_path: Path,
    smoke_test_stop: str | None,
    allow_expired: bool,
    reference_date: dt.date,
    min_valid_coords_pct: float | None = None,
) -> ValidationResult:
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {}

    if not sqlite_path.exists():
        return ValidationResult(False, [f"Database file does not exist: {sqlite_path}"], [], {})
    if sqlite_path.stat().st_size == 0:
        return ValidationResult(False, [f"Database file is empty: {sqlite_path}"], [], {})

    uri = f"file:{sqlite_path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        return ValidationResult(False, [f"Failed to open SQLite DB: {exc}"], [], {})

    try:
        # 1. PRAGMA user_version
        user_version = conn.execute("PRAGMA user_version;").fetchone()[0]
        stats["user_version"] = user_version
        if user_version != EXPECTED_SCHEMA_VERSION:
            errors.append(
                f"Expected PRAGMA user_version == {EXPECTED_SCHEMA_VERSION}, got {user_version}"
            )

        # 2. PRAGMA journal_mode
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        stats["journal_mode"] = journal_mode
        if journal_mode == "wal":
            errors.append("PRAGMA journal_mode must not be WAL for read-only mobile distribution")

        # 3. PRAGMA integrity_check
        integrity_rows = conn.execute("PRAGMA integrity_check;").fetchall()
        integrity_values = [str(r[0]) for r in integrity_rows]
        stats["integrity_check"] = integrity_values
        if integrity_values != ["ok"]:
            errors.append(f"PRAGMA integrity_check failed: {integrity_values[:5]}")

        # 4. Required tables and indexes
        existing_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view');"
            ).fetchall()
        }
        missing_tables = sorted(REQUIRED_TABLES - existing_tables)
        if missing_tables:
            errors.append(f"Missing required tables: {missing_tables}")

        existing_indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            ).fetchall()
        }
        missing_indexes = sorted(REQUIRED_INDEXES - existing_indexes)
        if missing_indexes:
            errors.append(f"Missing required indexes: {missing_indexes}")

        if missing_tables:
            return ValidationResult(False, errors, warnings, stats)

        # 5. Core table counts
        counts: dict[str, int] = {}
        for tbl in (
            "stops",
            "routes",
            "trips",
            "stop_times",
            "calendar",
            "calendar_dates",
            "shapes",
            "transfers",
        ):
            counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()[0])
        stats["counts"] = counts

        for required_non_empty in ("stops", "routes", "trips", "stop_times"):
            if counts[required_non_empty] <= 0:
                errors.append(f"Table '{required_non_empty}' must not be empty (count=0)")

        if counts["calendar"] == 0 and counts["calendar_dates"] == 0:
            errors.append("Both 'calendar' and 'calendar_dates' are empty; no active services")

        # 5b. Data quality metrics & coordinate sanity guard
        valid_coords = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM stops
                WHERE stop_lat BETWEEN 45.0 AND 54.0
                  AND stop_lon BETWEEN 10.0 AND 25.0
                """
            ).fetchone()[0]
        )
        valid_coords_pct = round(100.0 * valid_coords / max(1, counts["stops"]), 2)
        non_empty_headsigns = int(
            conn.execute(
                "SELECT COUNT(*) FROM trips WHERE trip_headsign IS NOT NULL AND TRIM(trip_headsign) != ''"
            ).fetchone()[0]
        )
        headsign_coverage_pct = round(100.0 * non_empty_headsigns / max(1, counts["trips"]), 2)
        trips_with_shape = int(
            conn.execute(
                "SELECT COUNT(*) FROM trips WHERE shape_id IS NOT NULL AND TRIM(shape_id) != ''"
            ).fetchone()[0]
        ) if counts["shapes"] > 0 else 0
        shapes_coverage_pct = round(100.0 * trips_with_shape / max(1, counts["trips"]), 2)
        stats["quality"] = {
            "valid_coords_pct": valid_coords_pct,
            "headsign_coverage_pct": headsign_coverage_pct,
            "shapes_coverage_pct": shapes_coverage_pct,
            "transfers_count": counts["transfers"],
        }
        # 6. feed_meta & validity checks
        meta = dict(conn.execute("SELECT key, value FROM feed_meta;").fetchall())
        stats["feed_meta"] = meta
        if meta.get("schema_version") != str(EXPECTED_SCHEMA_VERSION):
            errors.append(
                f"feed_meta.schema_version must be '{EXPECTED_SCHEMA_VERSION}', "
                f"got {meta.get('schema_version')!r}"
            )
        if not meta.get("region_id"):
            errors.append("feed_meta.region_id is missing or empty")

        threshold = (
            float(min_valid_coords_pct)
            if min_valid_coords_pct is not None
            else _resolve_min_valid_coords_pct(meta.get("region_id"))
        )
        stats["quality"]["min_valid_coords_pct"] = threshold
        if valid_coords_pct < threshold:
            errors.append(
                f"Too many invalid/out-of-bounds stop coordinates: only {valid_coords_pct}% valid "
                f"({valid_coords}/{counts['stops']}, min required {threshold}%)"
            )
        elif valid_coords_pct < DEFAULT_MIN_VALID_COORDS_PCT:
            warnings.append(
                f"Stop coordinates below {DEFAULT_MIN_VALID_COORDS_PCT:.0f}% "
                f"({valid_coords_pct}%, {valid_coords}/{counts['stops']}); "
                f"passes region threshold {threshold}%"
            )

        valid_to_raw = meta.get("valid_to", "")
        valid_to_date = _parse_yyyymmdd(valid_to_raw)
        if valid_to_date is None:
            errors.append(f"feed_meta.valid_to is missing or invalid YYYYMMDD: {valid_to_raw!r}")
        elif valid_to_date < reference_date:
            msg = f"Feed valid_to ({valid_to_raw}) is expired relative to {reference_date.strftime('%Y%m%d')}"
            if allow_expired:
                warnings.append(msg)
            else:
                errors.append(msg)

        # 7. FTS5 smoke test
        if smoke_test_stop:
            fts_query = build_fts_query(smoke_test_stop)
            if not fts_query:
                errors.append(f"Invalid smoke_test_stop query: {smoke_test_stop!r}")
            else:
                matches = conn.execute(
                    "SELECT stop_id, stop_name FROM stops_fts WHERE stops_fts MATCH ? LIMIT 5;",
                    (fts_query,),
                ).fetchall()
                stats["smoke_test_query"] = fts_query
                stats["smoke_test_matches"] = [
                    {"stop_id": row[0], "stop_name": row[1]} for row in matches
                ]
                if not matches:
                    errors.append(
                        f"FTS5 smoke test query {fts_query!r} (from {smoke_test_stop!r}) "
                        f"returned 0 matches"
                    )
    except sqlite3.Error as exc:
        errors.append(f"SQLite error during validation: {exc}")
    finally:
        conn.close()

    return ValidationResult(ok=len(errors) == 0, errors=errors, warnings=warnings, stats=stats)


def validate_database(
    db_path: Path,
    smoke_test_stop: str | None = None,
    allow_expired: bool = False,
    reference_date: dt.date | None = None,
    min_valid_coords_pct: float | None = None,
) -> ValidationResult:
    """Validate a .db or .db.gz GTFS SQLite database."""
    db_path = Path(db_path)
    ref_date = reference_date or dt.datetime.now(dt.timezone.utc).date()

    if db_path.suffix.lower() == ".gz":
        if not db_path.exists():
            return ValidationResult(False, [f"Compressed DB does not exist: {db_path}"], [], {})
        with tempfile.TemporaryDirectory(prefix="gtfs_validate_") as tmp_dir:
            extracted = Path(tmp_dir) / "extracted.db"
            try:
                with gzip.open(db_path, "rb") as src, extracted.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            except (OSError, EOFError, gzip.BadGzipFile) as exc:
                return ValidationResult(
                    False, [f"Failed to decompress gzip DB {db_path}: {exc}"], [], {}
                )
            return _validate_sqlite_file(
                extracted, smoke_test_stop, allow_expired, ref_date, min_valid_coords_pct
            )

    return _validate_sqlite_file(
        db_path, smoke_test_stop, allow_expired, ref_date, min_valid_coords_pct
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate a built GTFS SQLite database (.db or .db.gz) against schema_version=1."
    )
    parser.add_argument("--db", required=True, type=Path, help="Path to .db or .db.gz file")
    parser.add_argument(
        "--smoke-test-stop",
        default=None,
        help="ASCII stop name to test via stops_fts FTS5 search",
    )
    parser.add_argument(
        "--allow-expired",
        action="store_true",
        help="Allow expired valid_to dates (useful for static test fixtures)",
    )
    parser.add_argument(
        "--reference-date",
        default=None,
        help="Reference date in YYYYMMDD format (defaults to today UTC)",
    )
    parser.add_argument(
        "--min-valid-coords-pct",
        type=float,
        default=None,
        help="Override minimum valid stop coordinate percentage (defaults to regions.json or 90.0)",
    )
    args = parser.parse_args(argv)

    ref_date = None
    if args.reference_date:
        ref_date = _parse_yyyymmdd(args.reference_date)
        if ref_date is None:
            print(f"Invalid --reference-date: {args.reference_date!r}", file=sys.stderr)
            return 2

    result = validate_database(
        db_path=args.db,
        smoke_test_stop=args.smoke_test_stop,
        allow_expired=args.allow_expired,
        reference_date=ref_date,
        min_valid_coords_pct=args.min_valid_coords_pct,
    )
    print(json.dumps(dataclasses.asdict(result), indent=2, ensure_ascii=False))
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
