#!/usr/bin/env python3
"""Streaming GTFS ZIP -> SQLite builder (canonical schema_version = 1).

Produces a compact, read-only-optimized SQLite database (4096-byte page size,
DELETE journal mode, WITHOUT ROWID on high-volume tables, FTS4 stop search
index for universal Android SQLite compatibility, post-load indexes,
ANALYZE + VACUUM) plus deterministic gzip level-9 compression and SHA-256
checksums. Supports merging multiple GTFS ZIP feeds into a single regional DB
with feed-index ID prefixing to prevent primary/foreign-key collisions.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import datetime as dt
import gzip
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
import zipfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from unidecode import unidecode

try:
    from scripts.osm_shapes_enricher import enrich_sqlite_shapes_from_osm
except ImportError:
    SCRIPT_DIR = Path(__file__).resolve().parent
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    from osm_shapes_enricher import enrich_sqlite_shapes_from_osm  # type: ignore[no-redef]

SCHEMA_VERSION = 1
BATCH_SIZE = 20_000
HASH_CHUNK_SIZE = 1024 * 1024  # 1 MiB

logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class BuildResult:
    region_id: str
    db_path: Path
    gz_path: Path | None
    db_sha256: str
    uncompressed_size_bytes: int
    gz_sha256: str | None
    compressed_size_bytes: int | None
    feed_publisher_name: str
    feed_version: str
    valid_from: str
    valid_to: str
    timezone: str
    built_at: str
    counts: dict[str, int]
    elapsed_seconds: float


SCHEMA_DDL = """
CREATE TABLE feed_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE stops (
    stop_id TEXT PRIMARY KEY,
    stop_name TEXT NOT NULL,
    stop_name_ascii TEXT NOT NULL,
    stop_lat REAL NOT NULL,
    stop_lon REAL NOT NULL,
    location_type INTEGER NOT NULL DEFAULT 0,
    parent_station TEXT,
    platform_code TEXT,
    zone_id TEXT,
    wheelchair_boarding INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE routes (
    route_id TEXT PRIMARY KEY,
    agency_id TEXT,
    route_short_name TEXT NOT NULL,
    route_long_name TEXT,
    route_type INTEGER NOT NULL,
    route_color TEXT,
    route_text_color TEXT
);

CREATE TABLE trips (
    trip_id TEXT PRIMARY KEY,
    route_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    trip_headsign TEXT,
    direction_id INTEGER NOT NULL DEFAULT 0,
    block_id TEXT,
    shape_id TEXT,
    wheelchair_accessible INTEGER NOT NULL DEFAULT 0,
    bikes_allowed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE stop_times (
    trip_id TEXT NOT NULL,
    stop_sequence INTEGER NOT NULL,
    stop_id TEXT NOT NULL,
    arrival_sec INTEGER NOT NULL,
    departure_sec INTEGER NOT NULL,
    pickup_type INTEGER NOT NULL DEFAULT 0,
    drop_off_type INTEGER NOT NULL DEFAULT 0,
    shape_dist_traveled REAL,
    PRIMARY KEY (trip_id, stop_sequence)
) WITHOUT ROWID;

CREATE TABLE calendar (
    service_id TEXT PRIMARY KEY,
    monday INTEGER NOT NULL,
    tuesday INTEGER NOT NULL,
    wednesday INTEGER NOT NULL,
    thursday INTEGER NOT NULL,
    friday INTEGER NOT NULL,
    saturday INTEGER NOT NULL,
    sunday INTEGER NOT NULL,
    start_date INTEGER NOT NULL,
    end_date INTEGER NOT NULL
);

CREATE TABLE calendar_dates (
    service_id TEXT NOT NULL,
    date INTEGER NOT NULL,
    exception_type INTEGER NOT NULL,
    PRIMARY KEY (service_id, date)
);

CREATE TABLE shapes (
    shape_id TEXT NOT NULL,
    shape_pt_sequence INTEGER NOT NULL,
    shape_pt_lat REAL NOT NULL,
    shape_pt_lon REAL NOT NULL,
    shape_dist_traveled REAL,
    PRIMARY KEY (shape_id, shape_pt_sequence)
) WITHOUT ROWID;

CREATE TABLE transfers (
    from_stop_id TEXT NOT NULL,
    to_stop_id TEXT NOT NULL,
    transfer_type INTEGER NOT NULL DEFAULT 0,
    min_transfer_time INTEGER,
    PRIMARY KEY (from_stop_id, to_stop_id)
);

CREATE VIRTUAL TABLE stops_fts USING fts4(
    stop_id,
    stop_name,
    stop_name_ascii,
    notindexed=stop_id,
    tokenize=unicode61
);
"""

INDEX_DDL = """
CREATE INDEX idx_stop_times_stop_dep ON stop_times(stop_id, departure_sec);
CREATE INDEX idx_trips_route ON trips(route_id);
CREATE INDEX idx_trips_service ON trips(service_id);
CREATE INDEX idx_stops_parent ON stops(parent_station);
CREATE INDEX idx_stops_geo ON stops(stop_lat, stop_lon);
CREATE INDEX idx_calendar_dates_date ON calendar_dates(date);
CREATE INDEX idx_transfers_from ON transfers(from_stop_id);
"""


def parse_gtfs_time(value: str) -> int:
    """Parse GTFS HH:MM:SS time string to integer seconds since service midnight.

    Supports hours >= 24 (e.g. '25:15:00' -> 90900) and single-digit hours
    (e.g. '6:05:00' -> 21900).
    """
    text = value.strip()
    if not text:
        raise ValueError("Empty GTFS time string")
    parts = text.split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid GTFS time format: {value!r}")
    hours = int(parts[0])
    minutes = int(parts[1])
    seconds = int(parts[2])
    if hours < 0 or not (0 <= minutes < 60) or not (0 <= seconds < 60):
        raise ValueError(f"GTFS time out of range: {value!r}")
    return hours * 3600 + minutes * 60 + seconds


def normalize_ascii(text: str) -> str:
    """Transliterate Unicode text to lowercase ASCII with normalized whitespace."""
    ascii_text = unidecode(text).lower()
    return " ".join(ascii_text.split())


_SPACE_BEFORE_COMMA_RE = re.compile(r"\s+,")
_MULTI_SPACE_RE = re.compile(r"\s+")


def clean_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def clean_display_name(value: str | None) -> str | None:
    """Clean human-facing stop/headsign names (collapse whitespace, fix comma spacing)."""
    cleaned = clean_str(value)
    if cleaned is None:
        return None
    # Fix "Praha,Obora" -> "Praha, Obora" (avoiding decimal numbers like "1,5")
    fixed = re.sub(r"(?<!\d),(?=[^\s\d])", ", ", cleaned)
    fixed = _SPACE_BEFORE_COMMA_RE.sub(",", fixed)
    fixed = _MULTI_SPACE_RE.sub(" ", fixed).strip()
    return fixed if fixed else None


def parse_int(value: str | None, default: int = 0) -> int:
    if value is None:
        return default
    stripped = value.strip()
    if not stripped:
        return default
    try:
        return int(stripped)
    except ValueError:
        try:
            return int(float(stripped))
        except ValueError:
            return default


def parse_optional_int(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        try:
            return int(float(stripped))
        except ValueError:
            return None


def parse_optional_float(value: str | None) -> float | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return float(stripped)
    except ValueError:
        return None


def parse_coord(value: str | None) -> float:
    if value is None or not value.strip():
        raise ValueError("Missing coordinate value")
    return round(float(value.strip()), 5)


def parse_date_int(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if len(stripped) != 8 or not stripped.isdigit():
        return None
    year = int(stripped[0:4])
    month = int(stripped[4:6])
    day = int(stripped[6:8])
    try:
        dt.date(year, month, day)
    except ValueError:
        return None
    return int(stripped)


def find_zip_member(zf: zipfile.ZipFile, filename: str) -> str | None:
    """Locate a GTFS CSV member inside a ZIP archive (root or nested folder)."""
    target = filename.lower()
    candidates: list[tuple[int, str]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename
        if "__MACOSX" in name.split("/"):
            continue
        basename = name.rsplit("/", 1)[-1].lower()
        if basename == target:
            depth = name.count("/")
            candidates.append((depth, name))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][1]


def iter_csv_rows(zf: zipfile.ZipFile, filename: str) -> Iterator[dict[str, str]]:
    """Stream rows from a GTFS CSV inside a ZIP, stripping UTF-8 BOM & header whitespace."""
    member = find_zip_member(zf, filename)
    if member is None:
        return
    with zf.open(member, "r") as raw:
        text_stream = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="", errors="replace")
        reader = csv.DictReader(text_stream)
        if reader.fieldnames is None:
            return
        normalized_fields = [
            (field.lstrip("\ufeff").strip() if field is not None else "")
            for field in reader.fieldnames
        ]
        reader.fieldnames = normalized_fields
        for row in reader:
            if not row:
                continue
            # Ignore completely blank lines
            if all((v is None or not v.strip()) for k, v in row.items() if k is not None):
                continue
            yield row


def _flush_batch(cur: sqlite3.Cursor, sql: str, batch: list[tuple[Any, ...]]) -> int:
    if not batch:
        return 0
    cur.executemany(sql, batch)
    count = len(batch)
    batch.clear()
    return count


def _prefix_id(value: str | None, id_prefix: str) -> str | None:
    if value is None:
        return None
    return f"{id_prefix}{value}" if id_prefix else value


def _load_stops(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO stops (
            stop_id, stop_name, stop_name_ascii, stop_lat, stop_lon,
            location_type, parent_station, platform_code, zone_id, wheelchair_boarding
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "stops.txt"):
        stop_id = clean_str(row.get("stop_id"))
        stop_name = clean_display_name(row.get("stop_name"))
        if not stop_id or not stop_name:
            skipped += 1
            continue
        try:
            stop_lat = parse_coord(row.get("stop_lat"))
            stop_lon = parse_coord(row.get("stop_lon"))
        except ValueError:
            skipped += 1
            continue
        batch.append(
            (
                _prefix_id(stop_id, id_prefix),
                stop_name,
                normalize_ascii(stop_name),
                stop_lat,
                stop_lon,
                parse_int(row.get("location_type"), 0),
                _prefix_id(clean_str(row.get("parent_station")), id_prefix),
                clean_str(row.get("platform_code")),
                clean_str(row.get("zone_id")),
                parse_int(row.get("wheelchair_boarding"), 0),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in stops.txt", skipped)
    return total


def _load_routes(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO routes (
            route_id, agency_id, route_short_name, route_long_name,
            route_type, route_color, route_text_color
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "routes.txt"):
        route_id = clean_str(row.get("route_id"))
        if not route_id:
            skipped += 1
            continue
        route_long = clean_str(row.get("route_long_name"))
        route_short = clean_str(row.get("route_short_name")) or route_long or route_id
        batch.append(
            (
                _prefix_id(route_id, id_prefix),
                _prefix_id(clean_str(row.get("agency_id")), id_prefix),
                route_short,
                route_long,
                parse_int(row.get("route_type"), 3),
                clean_str(row.get("route_color")),
                clean_str(row.get("route_text_color")),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in routes.txt", skipped)
    return total


def _load_trips(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO trips (
            trip_id, route_id, service_id, trip_headsign, direction_id,
            block_id, shape_id, wheelchair_accessible, bikes_allowed
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "trips.txt"):
        trip_id = clean_str(row.get("trip_id"))
        route_id = clean_str(row.get("route_id"))
        service_id = clean_str(row.get("service_id"))
        if not trip_id or not route_id or not service_id:
            skipped += 1
            continue
        batch.append(
            (
                _prefix_id(trip_id, id_prefix),
                _prefix_id(route_id, id_prefix),
                _prefix_id(service_id, id_prefix),
                clean_display_name(row.get("trip_headsign")),
                parse_int(row.get("direction_id"), 0),
                _prefix_id(clean_str(row.get("block_id")), id_prefix),
                _prefix_id(clean_str(row.get("shape_id")), id_prefix),
                parse_int(row.get("wheelchair_accessible"), 0),
                parse_int(row.get("bikes_allowed"), 0),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in trips.txt", skipped)
    return total


def _load_stop_times(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO stop_times (
            trip_id, stop_sequence, stop_id, arrival_sec, departure_sec,
            pickup_type, drop_off_type, shape_dist_traveled
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "stop_times.txt"):
        trip_id = clean_str(row.get("trip_id"))
        stop_id = clean_str(row.get("stop_id"))
        seq = parse_optional_int(row.get("stop_sequence"))
        if not trip_id or not stop_id or seq is None:
            skipped += 1
            continue

        arr_raw = clean_str(row.get("arrival_time"))
        dep_raw = clean_str(row.get("departure_time"))
        if not arr_raw and not dep_raw:
            skipped += 1
            continue
        try:
            arr_sec = parse_gtfs_time(arr_raw) if arr_raw else parse_gtfs_time(dep_raw)  # type: ignore[arg-type]
            dep_sec = parse_gtfs_time(dep_raw) if dep_raw else arr_sec
        except ValueError:
            skipped += 1
            continue

        batch.append(
            (
                _prefix_id(trip_id, id_prefix),
                seq,
                _prefix_id(stop_id, id_prefix),
                arr_sec,
                dep_sec,
                parse_int(row.get("pickup_type"), 0),
                parse_int(row.get("drop_off_type"), 0),
                parse_optional_float(row.get("shape_dist_traveled")),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed/interpolated rows in stop_times.txt", skipped)
    return total


def _load_calendar(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO calendar (
            service_id, monday, tuesday, wednesday, thursday,
            friday, saturday, sunday, start_date, end_date
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "calendar.txt"):
        service_id = clean_str(row.get("service_id"))
        start_date = parse_date_int(row.get("start_date"))
        end_date = parse_date_int(row.get("end_date"))
        if not service_id or start_date is None or end_date is None:
            skipped += 1
            continue
        batch.append(
            (
                _prefix_id(service_id, id_prefix),
                parse_int(row.get("monday"), 0),
                parse_int(row.get("tuesday"), 0),
                parse_int(row.get("wednesday"), 0),
                parse_int(row.get("thursday"), 0),
                parse_int(row.get("friday"), 0),
                parse_int(row.get("saturday"), 0),
                parse_int(row.get("sunday"), 0),
                start_date,
                end_date,
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in calendar.txt", skipped)
    return total


def _load_calendar_dates(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO calendar_dates (
            service_id, date, exception_type
        ) VALUES (?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "calendar_dates.txt"):
        service_id = clean_str(row.get("service_id"))
        date_int = parse_date_int(row.get("date"))
        exc_type = parse_optional_int(row.get("exception_type"))
        if not service_id or date_int is None or exc_type is None:
            skipped += 1
            continue
        batch.append((_prefix_id(service_id, id_prefix), date_int, exc_type))
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in calendar_dates.txt", skipped)
    return total


def _load_shapes(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO shapes (
            shape_id, shape_pt_sequence, shape_pt_lat, shape_pt_lon, shape_dist_traveled
        ) VALUES (?, ?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "shapes.txt"):
        shape_id = clean_str(row.get("shape_id"))
        seq = parse_optional_int(row.get("shape_pt_sequence"))
        if not shape_id or seq is None:
            skipped += 1
            continue
        try:
            lat = parse_coord(row.get("shape_pt_lat"))
            lon = parse_coord(row.get("shape_pt_lon"))
        except ValueError:
            skipped += 1
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or abs(lat) <= 1.0 or abs(lon) <= 1.0:
            skipped += 1
            continue
        batch.append(
            (
                _prefix_id(shape_id, id_prefix),
                seq,
                lat,
                lon,
                parse_optional_float(row.get("shape_dist_traveled")),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in shapes.txt", skipped)
    return total


def _load_transfers(zf: zipfile.ZipFile, cur: sqlite3.Cursor, id_prefix: str = "") -> int:
    sql = """
        INSERT OR REPLACE INTO transfers (
            from_stop_id, to_stop_id, transfer_type, min_transfer_time
        ) VALUES (?, ?, ?, ?)
    """
    batch: list[tuple[Any, ...]] = []
    total = 0
    skipped = 0
    for row in iter_csv_rows(zf, "transfers.txt"):
        from_id = clean_str(row.get("from_stop_id"))
        to_id = clean_str(row.get("to_stop_id"))
        if not from_id or not to_id:
            skipped += 1
            continue
        batch.append(
            (
                _prefix_id(from_id, id_prefix),
                _prefix_id(to_id, id_prefix),
                parse_int(row.get("transfer_type"), 0),
                parse_optional_int(row.get("min_transfer_time")),
            )
        )
        if len(batch) >= BATCH_SIZE:
            total += _flush_batch(cur, sql, batch)
    total += _flush_batch(cur, sql, batch)
    if skipped:
        logger.warning("Skipped %d malformed rows in transfers.txt", skipped)
    return total


def _backfill_missing_headsigns(cur: sqlite3.Cursor) -> int:
    """Fill missing/blank trip_headsign values from each trip's final stop_name."""
    cur.execute(
        """
        UPDATE trips
        SET trip_headsign = (
            SELECT s.stop_name
            FROM stop_times st
            JOIN stops s ON s.stop_id = st.stop_id
            WHERE st.trip_id = trips.trip_id
            ORDER BY st.stop_sequence DESC
            LIMIT 1
        )
        WHERE trip_headsign IS NULL OR TRIM(trip_headsign) = ''
        """
    )
    updated = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    if updated:
        logger.info("Backfilled %d missing trip_headsign values from terminal stops", updated)
    return updated


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _feed_prefix_of(stop_id: str) -> str:
    idx = stop_id.find("_")
    return stop_id[: idx + 1] if idx > 0 and stop_id.startswith("f") else ""


def _generate_cross_feed_transfers(
    cur: sqlite3.Cursor,
    max_distance_m: float = 200.0,
    max_neighbors_per_stop: int = 5,
) -> int:
    """Generate bidirectional walking transfers between nearby stops from different feeds."""
    rows = cur.execute(
        """
        SELECT stop_id, stop_lat, stop_lon
        FROM stops
        WHERE location_type = 0 AND (stop_lat != 0.0 OR stop_lon != 0.0)
        """
    ).fetchall()
    if not rows:
        return 0

    cell_lat = 0.002  # ~222 m
    cell_lon = 0.003  # ~220 m at 49N
    grid: dict[tuple[int, int], list[tuple[str, str, float, float]]] = {}
    stops_with_prefix: list[tuple[str, str, float, float]] = []
    for stop_id, lat, lon in rows:
        prefix = _feed_prefix_of(stop_id)
        if not prefix:
            continue
        item = (stop_id, prefix, float(lat), float(lon))
        stops_with_prefix.append(item)
        key = (int(math.floor(lat / cell_lat)), int(math.floor(lon / cell_lon)))
        grid.setdefault(key, []).append(item)

    if len(grid) == 0:
        return 0

    to_insert: list[tuple[str, str, int, int]] = []
    for stop_id, prefix, lat, lon in stops_with_prefix:
        gx = int(math.floor(lat / cell_lat))
        gy = int(math.floor(lon / cell_lon))
        neighbors: list[tuple[float, str]] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other_id, other_prefix, olat, olon in grid.get((gx + dx, gy + dy), ()):
                    if other_prefix == prefix:
                        continue
                    dist = _haversine_m(lat, lon, olat, olon)
                    if dist <= max_distance_m:
                        neighbors.append((dist, other_id))
        if not neighbors:
            continue
        neighbors.sort(key=lambda item: item[0])
        for dist, other_id in neighbors[:max_neighbors_per_stop]:
            walk_sec = max(60, int(round(dist / 1.15)) + 30)
            to_insert.append((stop_id, other_id, 2, walk_sec))

    if not to_insert:
        return 0

    before = cur.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
    cur.executemany(
        """
        INSERT OR IGNORE INTO transfers (
            from_stop_id, to_stop_id, transfer_type, min_transfer_time
        ) VALUES (?, ?, ?, ?)
        """,
        to_insert,
    )
    after = cur.execute("SELECT COUNT(*) FROM transfers").fetchone()[0]
    inserted = max(0, int(after) - int(before))
    if inserted:
        logger.info("Generated %d cross-feed pedestrian transfers (<= %.0fm)", inserted, max_distance_m)
    return inserted


def _extract_feed_info(zf: zipfile.ZipFile) -> dict[str, str]:
    info: dict[str, str] = {}
    for row in iter_csv_rows(zf, "feed_info.txt"):
        info["feed_publisher_name"] = clean_str(row.get("feed_publisher_name")) or ""
        info["feed_version"] = clean_str(row.get("feed_version")) or ""
        start_int = parse_date_int(row.get("feed_start_date"))
        end_int = parse_date_int(row.get("feed_end_date"))
        if start_int is not None:
            info["feed_start_date"] = str(start_int)
        if end_int is not None:
            info["feed_end_date"] = str(end_int)
        break

    if not info.get("feed_publisher_name") or not info.get("agency_timezone"):
        for row in iter_csv_rows(zf, "agency.txt"):
            if not info.get("feed_publisher_name"):
                info["feed_publisher_name"] = clean_str(row.get("agency_name")) or ""
            if not info.get("agency_timezone"):
                info["agency_timezone"] = clean_str(row.get("agency_timezone")) or ""
            break
    return info


def _compute_validity_dates(
    cur: sqlite3.Cursor, feed_info: dict[str, str]
) -> tuple[str, str]:
    valid_from = feed_info.get("feed_start_date", "")
    valid_to = feed_info.get("feed_end_date", "")
    if valid_from and valid_to:
        return valid_from, valid_to

    candidates_min: list[int] = []
    candidates_max: list[int] = []

    cal_min, cal_max = cur.execute(
        "SELECT MIN(start_date), MAX(end_date) FROM calendar"
    ).fetchone()
    if cal_min is not None:
        candidates_min.append(int(cal_min))
    if cal_max is not None:
        candidates_max.append(int(cal_max))

    cd_min, cd_max = cur.execute(
        "SELECT MIN(date), MAX(date) FROM calendar_dates WHERE exception_type = 1"
    ).fetchone()
    if cd_min is None and cd_max is None:
        cd_min, cd_max = cur.execute(
            "SELECT MIN(date), MAX(date) FROM calendar_dates"
        ).fetchone()
    if cd_min is not None:
        candidates_min.append(int(cd_min))
    if cd_max is not None:
        candidates_max.append(int(cd_max))

    if not valid_from and candidates_min:
        valid_from = str(min(candidates_min))
    if not valid_to and candidates_max:
        valid_to = str(max(candidates_max))
    return valid_from, valid_to


class _HashingWriter:
    """Binary writer wrapper that computes SHA-256 and byte count on the fly."""

    def __init__(self, target: BinaryIO) -> None:
        self._target = target
        self._hasher = hashlib.sha256()
        self.bytes_written = 0

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        self._hasher.update(raw)
        self.bytes_written += len(raw)
        return self._target.write(raw)

    def flush(self) -> None:
        self._target.flush()

    @property
    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


def compute_file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def compress_db_gzip(db_path: Path, gz_path: Path) -> tuple[str, int, str, int]:
    """Compress SQLite file to deterministic .db.gz (level 9) while hashing both files.

    Returns (db_sha256, uncompressed_size_bytes, gz_sha256, compressed_size_bytes).
    """
    gz_path.parent.mkdir(parents=True, exist_ok=True)
    db_hasher = hashlib.sha256()
    uncompressed_bytes = 0

    with db_path.open("rb") as src, gz_path.open("wb") as raw_dst:
        hashed_dst = _HashingWriter(raw_dst)
        with gzip.GzipFile(
            filename="",
            mode="wb",
            compresslevel=9,
            fileobj=hashed_dst,  # type: ignore[arg-type]
            mtime=0,
        ) as gz_out:
            while True:
                chunk = src.read(HASH_CHUNK_SIZE)
                if not chunk:
                    break
                db_hasher.update(chunk)
                uncompressed_bytes += len(chunk)
                gz_out.write(chunk)
        hashed_dst.flush()

    return (
        db_hasher.hexdigest(),
        uncompressed_bytes,
        hashed_dst.hexdigest,
        hashed_dst.bytes_written,
    )


def _merge_feed_infos(feed_infos: list[dict[str, str]]) -> dict[str, str]:
    """Merge feed_info metadata from one or more GTFS feeds."""
    if len(feed_infos) == 1:
        return dict(feed_infos[0])

    publishers: list[str] = []
    versions: list[str] = []
    start_dates: list[int] = []
    end_dates: list[int] = []
    agency_tz = ""

    for info in feed_infos:
        pub = info.get("feed_publisher_name", "").strip()
        if pub and pub not in publishers:
            publishers.append(pub)
        ver = info.get("feed_version", "").strip()
        if ver and ver not in versions:
            versions.append(ver)
        if not agency_tz and info.get("agency_timezone"):
            agency_tz = info["agency_timezone"]
        s_int = parse_date_int(info.get("feed_start_date"))
        e_int = parse_date_int(info.get("feed_end_date"))
        if s_int is not None:
            start_dates.append(s_int)
        if e_int is not None:
            end_dates.append(e_int)

    merged: dict[str, str] = {
        "feed_publisher_name": " + ".join(publishers),
        "feed_version": "+".join(versions),
    }
    if agency_tz:
        merged["agency_timezone"] = agency_tz
    # Only trust feed_info bounds when every feed declared them; otherwise compute from calendar tables
    if len(start_dates) == len(feed_infos):
        merged["feed_start_date"] = str(min(start_dates))
    if len(end_dates) == len(feed_infos):
        merged["feed_end_date"] = str(max(end_dates))
    return merged


def build_gtfs_sqlite(
    gtfs_zip_path: Path | Sequence[Path],
    output_db_path: Path,
    region_id: str,
    timezone: str = "",
    output_gz_path: Path | None = None,
    *,
    enrich_osm_shapes: bool = False,
    bbox: dict[str, float] | None = None,
    overpass_urls: Sequence[str] | None = None,
    osm_session: Any | None = None,
) -> BuildResult:
    """Build canonical schema_version = 1 SQLite DB (and optional .db.gz) from 1+ GTFS ZIPs.

    When multiple GTFS ZIP paths are provided, all feed-scoped IDs (stop_id,
    parent_station, route_id, agency_id, trip_id, service_id, block_id,
    shape_id) are prefixed with ``f{idx}_`` so IDs from different feeds never
    collide. Single-ZIP builds preserve original IDs unchanged.
    """
    t0 = time.monotonic()
    if isinstance(gtfs_zip_path, (str, Path)):
        zip_paths = [Path(gtfs_zip_path)]
    else:
        zip_paths = [Path(p) for p in gtfs_zip_path]
    if not zip_paths:
        raise ValueError("At least one GTFS ZIP path must be provided")

    output_db_path = Path(output_db_path)
    output_db_path.parent.mkdir(parents=True, exist_ok=True)

    # Remove any pre-existing DB or journal files at target path
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = Path(f"{output_db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()

    built_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    multi_feed = len(zip_paths) > 1

    conn = sqlite3.connect(str(output_db_path))
    try:
        # Must be set before any tables are created
        conn.execute("PRAGMA page_size = 4096;")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        conn.execute("PRAGMA synchronous = OFF;")
        conn.execute("PRAGMA journal_mode = MEMORY;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -64000;")

        conn.executescript(SCHEMA_DDL)
        cur = conn.cursor()

        counts: dict[str, int] = {
            "stops": 0,
            "routes": 0,
            "trips": 0,
            "stop_times": 0,
            "calendar": 0,
            "calendar_dates": 0,
            "shapes": 0,
            "transfers": 0,
        }
        feed_infos: list[dict[str, str]] = []

        for idx, zpath in enumerate(zip_paths):
            id_prefix = f"f{idx}_" if multi_feed else ""
            with zipfile.ZipFile(zpath, "r") as zf:
                feed_infos.append(_extract_feed_info(zf))
                counts["stops"] += _load_stops(zf, cur, id_prefix)
                counts["routes"] += _load_routes(zf, cur, id_prefix)
                counts["trips"] += _load_trips(zf, cur, id_prefix)
                counts["stop_times"] += _load_stop_times(zf, cur, id_prefix)
                counts["calendar"] += _load_calendar(zf, cur, id_prefix)
                counts["calendar_dates"] += _load_calendar_dates(zf, cur, id_prefix)
                counts["shapes"] += _load_shapes(zf, cur, id_prefix)
                counts["transfers"] += _load_transfers(zf, cur, id_prefix)

        # Data quality post-processing: backfill missing headsigns & connect multi-feed stops
        _backfill_missing_headsigns(cur)
        if multi_feed:
            counts["transfers"] += _generate_cross_feed_transfers(cur)

        if enrich_osm_shapes and counts["shapes"] == 0:
            if bbox is None:
                logger.warning(
                    "[%s] enrich_osm_shapes=True but bbox is None; skipping OSM shapes enrichment.",
                    region_id,
                )
            else:
                try:
                    osm_summary = enrich_sqlite_shapes_from_osm(
                        conn=conn,
                        bbox=bbox,
                        region_id=region_id,
                        overpass_urls=overpass_urls,
                        session=osm_session,
                    )
                    counts["shapes"] = osm_summary.shape_points_inserted
                except Exception as exc:
                    logger.warning(
                        "[%s] Non-fatal OSM shapes enrichment failure (continuing with 0 shapes): %s",
                        region_id,
                        exc,
                    )

        feed_info = _merge_feed_infos(feed_infos)
        resolved_tz = timezone or feed_info.get("agency_timezone", "")
        valid_from, valid_to = _compute_validity_dates(cur, feed_info)

        meta_rows = [
            ("schema_version", str(SCHEMA_VERSION)),
            ("region_id", region_id),
            ("feed_publisher_name", feed_info.get("feed_publisher_name", "")),
            ("feed_version", feed_info.get("feed_version", "")),
            ("valid_from", valid_from),
            ("valid_to", valid_to),
            ("timezone", resolved_tz),
            ("built_at", built_at),
        ]
        cur.executemany("INSERT OR REPLACE INTO feed_meta(key, value) VALUES (?, ?)", meta_rows)

        # Populate and optimize FTS4 virtual table after stops bulk load
        cur.execute(
            "INSERT INTO stops_fts(stop_id, stop_name, stop_name_ascii) "
            "SELECT stop_id, stop_name, stop_name_ascii FROM stops;"
        )
        cur.execute("INSERT INTO stops_fts(stops_fts) VALUES('optimize');")

        # Create secondary indexes AFTER bulk inserts for maximum speed & compact B-trees
        conn.executescript(INDEX_DDL)
        conn.commit()

        # Finalize for Android OPEN_READONLY compatibility & minimum size
        conn.execute("PRAGMA journal_mode = DELETE;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("ANALYZE;")
        conn.execute("VACUUM;")
        conn.commit()
    finally:
        conn.close()

    if output_gz_path is not None:
        output_gz_path = Path(output_gz_path)
        db_sha256, uncompressed_size, gz_sha256, compressed_size = compress_db_gzip(
            output_db_path, output_gz_path
        )
    else:
        db_sha256 = compute_file_sha256(output_db_path)
        uncompressed_size = os.path.getsize(output_db_path)
        gz_sha256 = None
        compressed_size = None

    elapsed = round(time.monotonic() - t0, 3)
    return BuildResult(
        region_id=region_id,
        db_path=output_db_path,
        gz_path=output_gz_path,
        db_sha256=db_sha256,
        uncompressed_size_bytes=uncompressed_size,
        gz_sha256=gz_sha256,
        compressed_size_bytes=compressed_size,
        feed_publisher_name=feed_info.get("feed_publisher_name", ""),
        feed_version=feed_info.get("feed_version", ""),
        valid_from=valid_from,
        valid_to=valid_to,
        timezone=resolved_tz,
        built_at=built_at,
        counts=counts,
        elapsed_seconds=elapsed,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build a canonical schema_version=1 SQLite database from a GTFS ZIP."
    )
    parser.add_argument(
        "--gtfs",
        required=True,
        nargs="+",
        type=Path,
        help="Input GTFS .zip path(s) (pass multiple paths to merge into one regional DB)",
    )
    parser.add_argument("--out-db", required=True, type=Path, help="Output .db path")
    parser.add_argument("--out-gz", type=Path, default=None, help="Optional output .db.gz path")
    parser.add_argument("--region-id", required=True, help="Region identifier (e.g. cz_brno_jmk)")
    parser.add_argument("--timezone", default="", help="IANA timezone (e.g. Europe/Prague)")
    parser.add_argument(
        "--enrich-osm-shapes",
        action="store_true",
        help="Enrich shapes from OpenStreetMap Overpass API when shapes.txt is empty",
    )
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        metavar=("MIN_LAT", "MIN_LON", "MAX_LAT", "MAX_LON"),
        default=None,
        help="Bounding box for --enrich-osm-shapes",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    cli_bbox = None
    if args.bbox is not None:
        cli_bbox = {
            "min_lat": args.bbox[0],
            "min_lon": args.bbox[1],
            "max_lat": args.bbox[2],
            "max_lon": args.bbox[3],
        }

    result = build_gtfs_sqlite(
        gtfs_zip_path=args.gtfs,
        output_db_path=args.out_db,
        region_id=args.region_id,
        timezone=args.timezone,
        output_gz_path=args.out_gz,
        enrich_osm_shapes=args.enrich_osm_shapes,
        bbox=cli_bbox,
    )
    summary = dataclasses.asdict(result)
    summary["db_path"] = str(result.db_path)
    summary["gz_path"] = str(result.gz_path) if result.gz_path else None
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
